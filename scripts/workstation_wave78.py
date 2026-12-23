"""Offline Wave 7 & Wave 8 fixtures and SQLite assertions for the workstation SmokeTest.

Provides:
- Deterministic synthetic sweep seeding through ``backend.recommend.save_sweep``
  (one passing and one failing scorecard on ``SPY`` intraday; ``swing`` left empty).
- Deterministic offline ``backend.analyzer.Sources`` and mocked Tier 2 model
  (passing stock, forced gate failure where the model says "do" and gates override,
  and liquid option contract).
- Deterministic offline ``backend.news.fetch_news`` replacement (zero network).
- An offline ``SelectionFixture`` standing in for ``ai_router.ask_json`` in strategy selection.
- Read-only SQLite checks for strategy gate persistence, seeded scorecards,
  auto-selected runs (``strategy_selections``: AI pick, owner confirmations), and
  analyzer invocations.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from backend import analyzer, exits, recommend, sweep
from backend.scorecard import DEFAULT_GATE, build_scorecard
from backend.timeframes import EASTERN


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def future_option_expiry(today: date | None = None) -> str:
    """Return a deterministic future expiration date (YYYY-MM-DD) ~30 days ahead."""
    base = today or datetime.now(EASTERN).date()
    return (base + timedelta(days=30)).isoformat()


def build_synthetic_sweep(now: datetime | None = None) -> dict:
    """Build a small valid sweep result with one passing and one failing SPY intraday scorecard."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    generated_at = _iso(moment)

    def _card(strategy: str, *, win: float, loss: float, count: int, folds: list[float], params: dict) -> dict:
        pnls = [win if i % 2 == 0 else loss for i in range(count)]
        trades = [{"net_pnl": p, "gross_pnl": p + 1.0, "r_multiple": p / abs(loss)} for p in pnls]
        equities, equity = [10_000.0], 10_000.0
        for pnl in pnls:
            equity += pnl
            equities.append(equity)
        profile = exits.default_profile("intraday").to_dict()
        return build_scorecard(
            symbol="SPY",
            horizon="intraday",
            strategy=strategy,
            params=params,
            exit_profile=profile,
            interval="15m",
            interval_minutes=15,
            oos_trades=trades,
            oos_equities=equities,
            starting_equity=10_000.0,
            total_costs=float(count),
            fold_net=list(folds),
            trials=12,
            period={"start": "2026-01-02T14:30:00Z", "end": "2026-12-01T20:45:00Z"},
            tax_rate=0.35,
        )

    passing = _card(
        "ema_cross",
        win=35.0,
        loss=-15.0,
        count=120,
        folds=[120.0, 80.0, 60.0, -10.0],
        params={"ema_cross": {"short": 9, "long": 21}},
    )
    failing = _card(
        "rsi",
        win=10.0,
        loss=-15.0,
        count=40,
        folds=[-40.0, -30.0, 10.0, -20.0],
        params={},
    )
    assert passing["passed"] is True, passing
    assert failing["passed"] is False, failing

    # Automatic selection also needs a result above SPY at the same risk and a symbol-wide significant t (Prompt 87).
    passing["spy_benchmark"] = {"symbol": "SPY", "status": "ok", "beats": True}
    passing["engine_rules"] = sweep.ENGINE_RULES
    cards = [passing, failing]
    details = {}
    for card, folds_vals, deflated_t, sig in (
        (passing, [120.0, 80.0, 60.0, -10.0], 2.4, True),
        (failing, [-40.0, -30.0, 10.0, -20.0], -1.2, False),
    ):
        key = sweep.result_key(card["symbol"], card["horizon"], card["interval"], card["strategy"])
        details[key] = {
            "key": key,
            "folds": [{"fold": i + 1, "test_net_pnl": v} for i, v in enumerate(folds_vals)],
            "multiple_testing": {"t_stat": 6.0 if sig else -1.2, "deflated_t": deflated_t, "significant": sig,
                                 "trials": 12},
        }

    return {
        "generated_at": generated_at,
        "config": {"symbols": ["SPY"], "horizons": ["intraday"]},
        "config_hash": "smoke-wave7-seed",
        "pass_bar": DEFAULT_GATE.to_dict(),
        "tax_rate": 0.35,
        "scorecards": cards,
        "details": details,
        "loads": {},
        "summary": {
            "total": len(cards),
            "passed": 1,
            "none_pass": False,
            "passed_after_haircut": 1,
            "message": "1 of 2 strategies passed.",
            "ranked": [{"key": sweep.result_key("SPY", "intraday", "15m", "ema_cross"), "rank": 1}],
            "trials": {"intraday": 12},
        },
    }


def seed_scorecards(database: Path, *, now: datetime | None = None) -> dict:
    """Persist the synthetic sweep through the real backend.recommend.save_sweep path."""
    result = build_synthetic_sweep(now=now)
    sweep_id = recommend.save_sweep(database, result, fetch=False, now=now)
    return {
        "sweep_id": sweep_id,
        "symbol": "SPY",
        "horizon": "intraday",
        "interval": "15m",
        "passing_strategy": "ema_cross",
        "failing_strategy": "rsi",
        "empty_horizon": "swing",
    }


def regular_session_clock(now: datetime | None = None) -> datetime:
    """One hour into the latest regular session, so analyzer checks do not depend on when the SmokeTest runs."""
    now = now or datetime.now(UTC)
    day = now.astimezone(EASTERN).date()
    for _ in range(14):
        bounds = analyzer.session_bounds(day)
        if bounds and bounds[0] + timedelta(hours=1) <= now:
            return bounds[0] + timedelta(hours=1)
        day -= timedelta(days=1)
    raise RuntimeError("No regular session in the last 14 days: check the exchange calendar's date range.")


def _daily_bars(now: datetime, count: int = 260) -> list[dict]:
    """Completed weekday daily bars ending yesterday (rising 30 -> 50, prior high 50.5, vol 2M)."""
    today = now.astimezone(EASTERN).date()
    day = today - timedelta(days=1)
    days = []
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    out = []
    for index, current in enumerate(days):
        close = 30.0 + 20.0 * index / (count - 1)
        opened = datetime(current.year, current.month, current.day, 9, 30, tzinfo=EASTERN)
        out.append({
            "timestamp": _iso(opened),
            "open": round(close - 0.1, 4),
            "high": round(close + 0.5, 4),
            "low": round(close - 1.0, 4),
            "close": round(close, 4),
            "volume": 2_000_000,
        })
    return out


def _intraday_bars(now: datetime, minutes: int, price: float = 50.0) -> list[dict]:
    """Completed intraday bars with constant 2.0 range ending at ``now``, including today's session."""
    today = now.astimezone(EASTERN).date()
    days = []
    day = today
    while len(days) < 3:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    out = []
    for current in days:
        tick = datetime(current.year, current.month, current.day, 9, 30, tzinfo=EASTERN)
        close = datetime(current.year, current.month, current.day, 16, 0, tzinfo=EASTERN)
        while tick < close and tick + timedelta(minutes=minutes) <= now:
            out.append({
                "timestamp": _iso(tick),
                "open": price,
                "high": price + 1.0,
                "low": price - 1.0,
                "close": price,
                "volume": 10_000,
            })
            tick += timedelta(minutes=minutes)
    return out


class SelectionFixture:
    """Offline stand-in for ai_router.ask_json in strategy selection (Prompt 78 E): scores every candidate, picks
    the top shortlisted strategy, and records each task. No network, no keys."""

    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, task, *, instructions, payload, schema, timeout=None):
        from types import SimpleNamespace
        self.calls.append({"task": task, "symbol": payload.get("symbol")})
        if task == "strategy_check":
            output = {"regime": "trend", "catalyst": "clear", "summary": "Fixture check: steady trend.",
                      "candidates": [{"strategy": c["strategy"], "fit": 0.8 if c.get("scorecard") else 0.4,
                                      "reason": "Fixture fit."} for c in payload.get("candidates") or []]}
        else:
            shortlist = payload.get("shortlist") or []
            output = {"strategies": [{"strategy": c["strategy"]} for c in shortlist[:1]],
                      "rationale": "Fixture pick: best passing scorecard for the trend regime."}
        return SimpleNamespace(output=output, provider="fixture", model=f"scripted-{task}", fallback=False,
                               error=None, est_cost_usd=0.0)


class AnalyzerFixture:
    """Offline injectable data sources and mocked Tier 2 model for POST /api/analyze."""

    def __init__(self, *, clock=None):
        self.mode = "normal"
        self.calls: list[dict] = []
        self.account_calls = 0
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def expiry(self) -> str:
        return future_option_expiry(self._clock().astimezone(EASTERN).date())

    def set_mode(self, mode: str) -> dict:
        if mode not in ("normal", "gate_fail", "missing_history"):
            raise ValueError("mode must be 'normal', 'gate_fail' or 'missing_history'")
        self.mode = mode
        analyzer.clear_cache()
        return self.config()

    def config(self) -> dict:
        return {
            "mode": self.mode,
            "account_calls": self.account_calls,
            "option_underlying": "AAPL",
            "option_expiry": self.expiry,
            "option_strike": 51.0,
            "option_right": "call",
        }

    async def quotes(self, symbols: list[str]) -> dict:
        now_ms = int(self._clock().timestamp() * 1000)
        out = {}
        for symbol in symbols:
            sym = str(symbol).upper()
            if self.mode == "gate_fail":
                out[sym] = {
                    "id": sym,
                    "price": 51.40,
                    "last": 51.40,
                    "bid": 51.00,
                    "ask": 51.80,
                    "bid_size": 200,
                    "ask_size": 200,
                    "quote_time_ms": now_ms - 500,
                    "recv_ts_ms": now_ms - 400,
                    "time": now_ms - 500,
                    "feed": "schwab",
                }
            else:
                out[sym] = {
                    "id": sym,
                    "price": 51.01,
                    "last": 51.01,
                    "bid": 51.00,
                    "ask": 51.02,
                    "bid_size": 500,
                    "ask_size": 400,
                    "quote_time_ms": now_ms - 500,
                    "recv_ts_ms": now_ms - 400,
                    "time": now_ms - 500,
                    "feed": "schwab",
                }
        return out

    async def bars(self, symbol: str, horizon: str, interval: str, *, start, end, db_path,
                   refresh: bool = False) -> dict:
        now = self._clock()
        minutes = {"1m": 1, "15m": 15, "1d": 390}[interval]
        if self.mode == "missing_history" and not refresh:
            return {
                "bars": [],
                "interval_minutes": minutes,
                "history_meta": {
                    "status": "rate_limited",
                    "source": None,
                    "recovered": False,
                    "stale": False,
                    "stale_reason": None,
                    "retryable": True,
                    "http_status": 429,
                    "detail": "Fixture rate limit prevented bar history load.",
                },
            }
        rows = _daily_bars(now) if interval == "1d" else _intraday_bars(now, minutes)
        if self.mode == "missing_history" and refresh:
            return {
                "bars": rows,
                "interval_minutes": minutes,
                "source": "schwab",
                "history_meta": {
                    "status": "recovered",
                    "source": "schwab",
                    "recovered": True,
                    "stale": False,
                    "stale_reason": None,
                    "retryable": False,
                    "http_status": None,
                    "detail": None,
                },
            }
        return {"bars": rows, "interval_minutes": minutes}

    def account(self, db_path, portfolio_id):
        self.account_calls += 1
        return analyzer._default_account(db_path, portfolio_id)

    async def chain(self, db_path, underlying: str, expiry: str, strike: float) -> dict:
        now_ms = int(self._clock().timestamp() * 1000)
        sym = str(underlying).upper()
        strike_val = float(strike)
        contracts = []
        for right, kind, delta in (("call", "CALL", 0.52), ("put", "PUT", -0.48)):
            contracts.append({
                "symbol": analyzer.option_code(sym, expiry, strike_val, right),
                "underlying": sym,
                "expiry": expiry,
                "kind": kind,
                "strike": strike_val,
                "bid": 0.20,
                "ask": 0.21,
                "bid_size": 50,
                "ask_size": 40,
                "volume": 1500,
                "open_interest": 3000,
                "imp_vol": 0.30,
                "delta": delta,
                "gamma": 0.05,
                "theta": -0.04,
                "vega": 0.04,
                "quote_time_ms": now_ms - 500,
                "recv_ts_ms": now_ms - 400,
                "time": now_ms - 500,
                "delayed": False,
                "delay": 0,
                "history": [0.20, 0.25, 0.30, 0.35, 0.40],
                "source": "Schwab",
            })
        return {"spot": 51.01, "spot_time": now_ms - 500, "contracts": contracts}

    async def news(self, symbol: str, context: dict) -> dict:
        return {
            "status": "no_news",
            "used": False,
            "material": None,
            "category": None,
            "horizon": None,
            "reason": "No recent headlines in offline fixture.",
            "summary": "",
            "count": 0,
        }

    async def ask(self, payload: dict) -> tuple[str, str]:
        """Mocked Tier 2 model: always returns schema-valid 'do' so gate failures prove override enforcement."""
        targets = payload.get("targets") or []
        self.calls.append({
            "mode": self.mode,
            "horizon": payload.get("horizon"),
            "reasons": list(payload.get("user_reasons") or []),
            "reasoning": (payload.get("user_reasoning") or {}).get("text", ""),
            "targets": [t.get("target") for t in targets],
        })
        results = []
        for item in targets:
            label = item.get("label") or "target"
            results.append({
                "index": item["index"],
                "verdict": "do",
                "confidence": 0.78,
                "headline": f"Fixture model approves {label} ({payload.get('horizon')})",
                "flaws": [{"severity": "low", "text": "Fixture note: confirm live liquidity before entry."}],
                "would_change_if": ["Price closes back below the prior day high."],
                "reasoning_summary": "Fixture review checked trend alignment, liquidity and risk sizing.",
            })
        return "fixture-reasoning-model", json.dumps({"results": results})

    def sources(self) -> analyzer.Sources:
        return analyzer.Sources(
            quotes=self.quotes,
            bars=self.bars,
            chain=self.chain,
            news=self.news,
            evidence=analyzer._default_evidence,
            account=self.account,
            ask=self.ask,
            model_configured=lambda: True,
            schwab_state=lambda: "ok",
            calendar=lambda: [],
            overnight=lambda: False,
            clock=self._clock,
        )


async def fixture_news(ticker: str | None = None, *, limit: int = 8, ttl: float = 180.0) -> dict:
    """Offline deterministic replacement for backend.news.fetch_news (zero network calls)."""
    now_iso = datetime.now(UTC).isoformat()
    if ticker:
        sym = str(ticker).upper()
        items = [{
            "id": f"smoke-news-{sym.lower()}-1",
            "title": f"{sym} fixture headline: steady volume in regular session",
            "publisher": "Fixture Wire",
            "published_utc": now_iso,
            "url": "",
            "description": "Offline SmokeTest fixture headline.",
            "tickers": [sym],
            "macro": False,
            "insights": [{"ticker": sym, "sentiment": "positive", "reasoning": "Fixture sentiment."}],
        }]
    else:
        items = [{
            "id": "smoke-news-macro-1",
            "title": "Fixture Macro: Fed minutes keep rate outlook unchanged",
            "publisher": "Fixture Macro Desk",
            "published_utc": now_iso,
            "url": "",
            "description": "Offline SmokeTest macro headline.",
            "tickers": ["SPY"],
            "macro": True,
            "insights": [],
        }]
    return {
        "status": "ok",
        "scope": "ticker" if ticker else "market",
        "ticker": str(ticker).upper() if ticker else None,
        "items": items[:limit],
        "error": None,
        "fetched_at": now_iso,
    }


def read_strategy_gate_row(database: Path) -> dict:
    """Read strategy_gate_settings directly from SQLite (read-only)."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT pass_bar, tax_rate, updated_at FROM strategy_gate_settings WHERE id = 1"
        ).fetchone()
    if row is None:
        return {"present": False, "pass_bar": None, "tax_rate": None, "updated_at": None}
    return {
        "present": True,
        "pass_bar": json.loads(row[0]),
        "tax_rate": float(row[1]),
        "updated_at": row[2],
    }


def check_wave78_sqlite(database: Path, state: dict | None = None) -> None:
    """Verify Wave 7 & Wave 8 SQLite persistence and recorded fixture calls."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        gate_row = connection.execute(
            "SELECT pass_bar, tax_rate, updated_at FROM strategy_gate_settings WHERE id = 1"
        ).fetchone()
        assert gate_row is not None, "Expected strategy_gate_settings row in SQLite."
        pass_bar = json.loads(gate_row[0])
        assert abs(pass_bar["min_profit_factor"] - DEFAULT_GATE.min_profit_factor) < 1e-9, pass_bar
        assert abs(float(gate_row[1]) - 0.35) < 1e-9, gate_row
        assert gate_row[2], "Expected updated_at timestamp on strategy_gate_settings."

        cards = connection.execute(
            """SELECT symbol, horizon, interval, strategy, passed
               FROM strategy_scorecards ORDER BY symbol, horizon, strategy"""
        ).fetchall()
        assert ("SPY", "intraday", "15m", "ema_cross", 1) in cards, cards
        assert ("SPY", "intraday", "15m", "rsi", 0) in cards, cards
        assert not any(row[1] == "swing" for row in cards), cards

        runs = connection.execute(
            """SELECT r.id, r.symbol, r.interval, r.enabled, s.strategy, s.horizon, s.selection, s.ai_review
               FROM paper_automation_runs r
               JOIN automation_run_settings s ON s.run = r.id
               WHERE r.test_mode = 0
               ORDER BY r.rowid"""
        ).fetchall()
        assert not any(row[3] == 1 for row in runs), f"Left an active automation run: {runs}"
        auto_runs = [row for row in runs if row[1] == "SPY" and row[2] == "15m" and row[4] == "auto"
                     and row[5] == "intraday" and row[6] == "auto" and row[7] == 1]
        assert len(auto_runs) >= 2, f"Missing AI-reviewed auto-selected SPY/MSFT runs in SQLite: {runs}"
        events = connection.execute(
            """SELECT e.run, e.kind, e.actor, e.elapsed_seconds, json_extract(e.feasibility_json, '$.outcome'),
                      r.paused_at, r.resumed_at
               FROM automation_run_events e JOIN paper_automation_runs r ON r.id=e.run
               JOIN automation_run_settings s ON s.run=r.id
               WHERE s.selection='auto' AND r.interval='15m' ORDER BY e.at"""
        ).fetchall()
        assert len(events) == 2 and events[0][0] == events[1][0], events
        assert [row[1:3] for row in events] == [("pause", "owner"), ("resume", "owner")], events
        assert events[1][3] >= 0 and events[1][4] in ("feasible", "feasible_with_changes"), events
        assert events[1][5] is None and events[1][6], events
        selections = {}
        for run_id, *_ in auto_runs:
            selections[run_id] = connection.execute(
                """SELECT symbol, trigger, status, source, active_json, check_provider
                   FROM strategy_selections WHERE run = ? ORDER BY id""", (run_id,)).fetchall()
        confirmed_run = next((rows for rows in selections.values() if any(
            r[0] == "MSFT" and r[1] == "start" and r[3] == "owner" for r in rows)), None)
        assert confirmed_run, f"Missing owner-confirmed MSFT start selection: {selections}"
        assert any(r[0] == "SPY" and r[1] == "start" and r[3] == "ai" and r[2] == "active"
                   and r[5] == "fixture" and '"ema"' in r[4] for r in confirmed_run), confirmed_run
        later = next((rows for rows in selections.values() if any(
            r[0] == "MSFT" and r[1] == "start" and r[2] == "awaiting_confirmation" for r in rows)), None)
        assert later and any(r[0] == "MSFT" and r[1] == "confirm" and r[3] == "owner" for r in later), \
            f"Missing watch-only MSFT start followed by a live confirmation: {selections}"
        legacy_actions = {row[4] for row in runs if row[1] == "SPY" and row[2] == "15m" and row[6] is None}
        assert not legacy_actions & {"rsi", "ema"}, f"The desk must not start a fixed-strategy run: {runs}"
        assert not any(
            row[1] == "AAPL" and row[5] == "swing"
            for row in runs
        ), f"Make a paper plan must not start an AAPL swing run: {runs}"

    if state is not None:
        custom = state.get("gate_db_custom") or {}
        assert custom.get("present") is True, custom
        assert abs(custom["pass_bar"]["min_profit_factor"] - 1.6) < 1e-9, custom
        assert abs(custom["tax_rate"] - 0.25) < 1e-9, custom

        starts = state.get("automation_starts") or []
        assert any(
            item.get("symbols") == ["SPY", "MSFT"] and item.get("horizon") == "intraday"
            and item.get("selection") == "auto" and item.get("strategy") is None
            and item.get("confirmed", {}).keys() == {"MSFT"}
            for item in starts
        ), f"Missing auto start request confirming MSFT: {starts}"
        assert any(
            item.get("symbols") == ["SPY", "MSFT"] and item.get("selection") == "auto" and item.get("confirmed") == {}
            for item in starts
        ), f"Missing unconfirmed auto start request: {starts}"
        tasks = {(call.get("symbol"), call.get("task")) for call in state.get("selection_calls") or []}
        assert {("SPY", "strategy_check"), ("SPY", "strategy_pick")} <= tasks, tasks

        analyzer_calls = state.get("analyzer_calls") or []
        assert len(analyzer_calls) >= 3, f"Expected >=3 offline analyzer calls: {analyzer_calls}"
        assert any(
            c.get("mode") == "normal" and c.get("horizon") == "swing" and "Breakout" in (c.get("reasons") or [])
            and c.get("reasoning")
            for c in analyzer_calls
        ), analyzer_calls
        assert any(c.get("mode") == "gate_fail" for c in analyzer_calls), analyzer_calls
        assert any(
            any(t.get("kind") == "option" for t in (c.get("targets") or []))
            for c in analyzer_calls
        ), analyzer_calls

    print(
        "SQLite PASS: strategy gate persisted and reset; seeded SPY scorecards stored; "
        "auto-selected runs stored the AI pick for SPY and owner confirmations for untested MSFT; "
        "Make a paper plan created no run.",
        flush=True,
    )
