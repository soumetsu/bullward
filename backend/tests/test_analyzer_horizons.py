"""Horizon-specific analyzer reasoning: long-term holds and swing ideas do not use scalp-grade gates.

Scalp and intraday keep the strict quote-age, spread and ATR gates. Swing relaxes the spread cap and does not wait on
an old quote. Long-term judges the multi-year trend, returns and drawdowns; spread and quote age are notes, not
gate failures, while missing or short daily history is insufficient data, and timing-strategy scorecards are not consulted. All sources are fakes."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from backend import analyzer, analyzer_routes, news, paper_automation, risk
from backend.tests.test_analyzer import NOW, NOW_MS, Fakes, daily_bars, run, stock_quote, stock_request

WIDE = dict(bid=49.50, ask=50.50, last=50.0, price=50.0)          # 2% spread
OLD_MS = NOW_MS - 3 * 3600 * 1000                                    # three hours old


@pytest.fixture(autouse=True)
def _fresh_cache():
    analyzer.clear_cache()
    yield
    analyzer.clear_cache()


class ContextFakes(Fakes):
    """Records the news context and lets a test replace the daily bars."""

    def __init__(self, *, daily=None, **kwargs):
        super().__init__(**kwargs)
        # Five years of daily bars: a long-term verdict needs at least three.
        self.news_contexts, self.daily = [], daily_bars(count=1300) if daily is None else daily

    async def news(self, symbol, context):
        self.news_contexts.append(dict(context))
        return await super().news(symbol, context)

    async def bars(self, symbol, horizon, interval, *, start, end, db_path):
        if interval == "1d" and self.daily is not None:
            self.calls["bars"] += 1
            return {"bars": self.daily, "interval_minutes": 390}
        return await super().bars(symbol, horizon, interval, start=start, end=end, db_path=db_path)


def long_term(**over):
    return stock_request(horizon="long_term", **over)


# --------------------------------------------------------------------------- long-term


def test_long_term_wide_spread_and_old_quote_are_notes_not_gate_failures():
    fakes = ContextFakes(quote=stock_quote(**WIDE, quote_time_ms=OLD_MS, time=OLD_MS, recv_ts_ms=OLD_MS))
    body = run(long_term(), fakes)
    result = body["results"][0]
    assert result["gate"] == {"passed": True, "failures": []}
    assert body["stale"] is False
    assert not any("forced to wait" in note for note in body["notes"])
    texts = " ".join(f["text"] for f in result["flaws"])
    assert "spread is 2.00% of price" in texts and "use a limit order" in texts.lower()
    assert "min old" in texts
    assert fakes.calls["evidence"] == 0
    assert result["facts"]["backtest"]["status"] == "not_applicable"


def test_same_wide_spread_still_fails_scalp():
    result = run(stock_request(), Fakes(quote=stock_quote(**WIDE)))["results"][0]
    assert {f["code"] for f in result["gate"]["failures"]} >= {"spread_pct_too_wide"}
    assert result["verdict"] == "avoid"


def test_long_term_stop_is_thesis_level_and_sizes_about_five_percent():
    result = run(long_term(), ContextFakes())["results"][0]
    r = result["risk"]
    entry = 50.02                                   # ask
    assert r["entry"] == pytest.approx(entry)
    assert r["stop"] == pytest.approx(entry * 0.8, abs=1e-3)
    assert r["target"] is None and r["exit_profile"]["kind"] == "long_term"
    # 1% of 100,000 at risk over a 10.004 stop plus 0.01 slippage -> 99 shares (about 5% of equity).
    assert r["quantity"] == 99
    assert "thesis" in r["note"] and "paper order ticket" in r["note"]


def test_long_term_without_cached_history_is_insufficient_data_not_a_missing_atr():
    result = run(long_term(), ContextFakes(daily=[]))["results"][0]
    assert [f["code"] for f in result["gate"]["failures"]] == ["history_missing"]
    assert result["risk"]["quantity"] > 0
    assert any("No cached daily history" in f["text"] for f in result["flaws"])
    assert result["verdict"] == "wait"


def test_long_term_uptrend_with_no_concerns_is_do():
    result = run(long_term(), ContextFakes())["results"][0]
    lt = result["facts"]["long_term"]
    assert lt["trend"] == "up" and lt["history_years"] >= 1
    assert result["verdict"] == "do"
    assert "long-term" in result["headline"]


def test_long_term_downtrend_is_flagged_and_waits():
    falling = daily_bars(count=1300, start=90.0, end=50.0)
    result = run(long_term(), ContextFakes(daily=falling))["results"][0]
    assert result["facts"]["long_term"]["trend"] == "down"
    assert any("200-day average" in f["text"] and f["severity"] == "medium" for f in result["flaws"])
    assert result["verdict"] == "wait"
    assert any("reclaims" in line for line in result["would_change_if"])


def test_long_term_news_window_is_a_week_and_payload_carries_guidance():
    seen = []
    fakes = ContextFakes(ask=lambda payload: seen.append(payload) or ("gpt-test", json.dumps({"results": [{
        "index": 0, "verdict": "do", "confidence": 0.6, "headline": "ok", "flaws": [], "would_change_if": [],
        "reasoning_summary": "ok"}]})), model_configured=True)
    run(long_term(), fakes)
    assert fakes.news_contexts[0]["window_hours"] == 168 and fakes.news_contexts[0]["horizon"] == "long_term"
    assert "Months to years" in seen[0]["horizon_guidance"]
    assert seen[0]["targets"][0]["facts"]["long_term"]["trend"] == "up"
    run(stock_request(), fakes)
    assert fakes.news_contexts[-1]["window_hours"] == 12


def test_long_term_facts_are_exact_on_a_known_series():
    bars = daily_bars(count=800, start=100.0, end=200.0)
    bench = daily_bars(count=800, start=100.0, end=120.0)
    lt = analyzer.long_term_facts(bars, bench, 200.0)
    assert lt["trend"] == "up" and lt["max_drawdown_pct"] == 0.0 and lt["current_drawdown_pct"] == 0.0
    assert lt["history_years"] == pytest.approx(3.1, abs=0.1)
    assert lt["return_1y_pct"] is not None and lt["return_1y_pct"] > lt["benchmark_return_1y_pct"]
    assert lt["relative_1y_pct"] == pytest.approx(lt["return_1y_pct"] - lt["benchmark_return_1y_pct"], abs=0.01)
    assert lt["cagr_3y_pct"] is not None and lt["cagr_5y_pct"] is None
    assert analyzer.long_term_facts([], [], None)["trend"] == "unknown"


def test_long_term_option_keeps_liquidity_gates():
    from backend.tests.test_analyzer import option_request, option_row
    fakes = Fakes(chain={"spot": 50.01, "spot_time": NOW_MS - 500, "contracts": [option_row(bid=0.50, ask=1.50)]})
    result = run(option_request(horizon="long_term"), fakes)["results"][0]
    assert any(f["code"].startswith("spread") for f in result["gate"]["failures"])
    assert result["verdict"] != "do"
    assert any("LEAPS" in f["text"] for f in result["flaws"])


# --------------------------------------------------------------------------- swing


def test_swing_allows_a_wider_spread_than_scalp():
    quote = stock_quote(bid=50.00, ask=50.10, last=50.05, price=50.05)   # about 20 bps
    scalp = run(stock_request(), Fakes(quote=quote))["results"][0]
    swing = run(stock_request(horizon="swing"), Fakes(quote=quote))["results"][0]
    assert any(f["code"].startswith("spread") for f in scalp["gate"]["failures"])
    assert not any(f["code"].startswith("spread") for f in swing["gate"]["failures"])


def test_swing_old_quote_is_a_note_not_a_forced_wait():
    body = run(stock_request(horizon="swing"),
               Fakes(quote=stock_quote(quote_time_ms=OLD_MS, time=OLD_MS, recv_ts_ms=OLD_MS)))
    result = body["results"][0]
    assert body["stale"] is False and result["gate"]["passed"] is True
    assert any("min old" in f["text"] and f["severity"] == "low" for f in result["flaws"])
    assert run(stock_request(), Fakes(quote=stock_quote(quote_time_ms=OLD_MS, time=OLD_MS,
                                                        recv_ts_ms=OLD_MS)))["results"][0]["verdict"] == "wait"


def test_stock_limits_for_each_horizon():
    assert risk.stock_limits_for("scalp") is risk.STOCK_LIMITS
    assert risk.stock_limits_for("intraday") is risk.INTRADAY_STOCK_LIMITS
    assert risk.stock_limits_for(None) is risk.STOCK_LIMITS
    assert risk.stock_limits_for("swing") is risk.SWING_STOCK_LIMITS
    assert risk.SWING_STOCK_LIMITS.max_quote_age_ms == risk.STOCK_LIMITS.max_quote_age_ms
    assert risk.INTRADAY_STOCK_LIMITS.max_quote_age_ms == risk.STOCK_LIMITS.max_quote_age_ms


def test_engine_swing_entry_uses_the_swing_spread_cap(monkeypatch):
    quote = {"bid": 50.00, "ask": 50.10, "bid_size": 100, "ask_size": 100, "last": 50.05,
             "quote_time_ms": NOW_MS - 500, "recv_ts_ms": NOW_MS - 400}

    class Connection:
        def execute(self, sql, params):
            class Rows:
                def fetchone(self):
                    return (json.dumps(quote),)
            return Rows()

    monkeypatch.setattr(paper_automation, "_last_trade", lambda connection, symbol: {"id": 1})
    gates, refusal = paper_automation._stock_quote_gate(Connection(), "AAPL", NOW, interval="1d")
    assert refusal is None and gates["ok"] is True
    gates, refusal = paper_automation._stock_quote_gate(Connection(), "AAPL", NOW, interval="1m")
    assert refusal and "spread" in refusal.lower()


# --------------------------------------------------------------------------- request validation and news window


def test_request_hold_days_limit_depends_on_horizon():
    target = [{"kind": "stock", "symbol": "AAPL"}]
    ok = analyzer_routes.AnalyzeRequest(targets=target, horizon="long_term", hold_days=730)
    assert ok.to_request()["hold_days"] == 730
    with pytest.raises(ValidationError):
        analyzer_routes.AnalyzeRequest(targets=target, horizon="swing", hold_days=200)
    with pytest.raises(ValidationError):
        analyzer_routes.AnalyzeRequest(targets=target, horizon="long_term", hold_days=analyzer.LONG_TERM_MAX_HOLD_DAYS + 1)


def test_decision_news_window_widens_the_fetch_and_prefilter():
    now = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    four_days_ago = (now - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    calls = []

    def fetch(ticker, *, limit, lookback=None):
        calls.append(lookback)
        item = news.normalize_item({"id": "a1", "title": "Company raises full-year outlook",
                                    "published_utc": four_days_ago, "tickers": ["AAPL"],
                                    "publisher": {"name": "Wire"}})
        return {"status": "ok", "items": [item] if ticker else []}

    judge = lambda payload: {"material": "yes", "reason": "guidance", "horizon": "long_term"}
    news.clear_relevance_cache()
    narrow = asyncio.run(news.decision_news_async("AAPL", fetch=lambda t, *, limit: fetch(t, limit=limit),
                                                  judge=judge, now=now))
    assert narrow["status"] == "no_news"
    wide = asyncio.run(news.decision_news_async("AAPL", fetch=fetch, judge=judge, now=now,
                                                window=timedelta(days=7)))
    assert wide["status"] == "judged" and wide["material"] is True and wide["horizon"] == "long_term"
    assert calls[-1] == timedelta(days=7)
    news.clear_relevance_cache()


def test_long_term_small_account_waits_with_a_clear_reason_instead_of_avoid():
    small = {"id": "live", "equity": 900.0, "cash": 900.0, "option_power": 900.0, "risk_level": "balanced",
             "positions": []}
    result = run(long_term(), ContextFakes(account=small))["results"][0]
    failure = next(f for f in result["gate"]["failures"] if f["code"] == "size_zero")
    assert "thesis stop" in failure["detail"] and "risk budget" in failure["detail"]
    assert result["verdict"] == "wait"
    assert run(stock_request(), Fakes(account=small, quote=stock_quote()))["results"][0]["verdict"] in ("do", "wait")
