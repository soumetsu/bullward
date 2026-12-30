"""Shadow arena: isolated books on one snapshot, counterfactuals, hook faults, the report and the guarded routes.

Offline: evaluators and hooks are scripted here and no model or network is used."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import math
import sqlite3
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import backend
from backend import arena_routes, auth, costs, exits, shadow_arena as arena
from backend.timeframes import session_bounds
from backend.workspace import DEFAULT_PROFILE_ID

START = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)          # the Monday before the first step, ahead of the open
STEP = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
PROFILE = exits.default_profile("swing").to_dict()


def quote(price, at, **changes):
    ms = int(at.timestamp() * 1000)
    return {"bid": price - 0.01, "ask": price + 0.01, "last": price, "bid_size": 10, "ask_size": 10,
            "quote_time_ms": ms, "recv_ts_ms": ms, **changes}


def entry(symbol, quantity, distance=5.0, sleeve="momentum", **changes):
    return {"symbol": symbol, "sleeve": sleeve, "quantity": quantity, "stop_distance": distance,
            "exit_profile": PROFILE, **changes}


def reply(entries=(), sells=(), fund=None, skipped=()):
    return {"macro_regime": {"label": "risk_on", "scalar": 1.0}, "open_stop_risk_pct": 0.0, "stop_risk_cap_pct": 0.07,
            "remaining_risk_budget_pct": 0.07, "entries": list(entries), "exits": list(sells),
            "defensive_allocation": fund, "skipped": list(skipped)}


def scripted(plan):
    """An evaluator that follows {step time: reply or function(inputs) -> reply}; other steps do nothing."""
    def evaluate(**inputs):
        planned = plan.get(inputs["as_of"], reply())
        return planned(inputs) if callable(planned) else planned
    return evaluate


def challenger(kind="custom", label=None, **config):
    return {"kind": kind, "label": label or kind, "config": config}


def create(db, *challengers, cash=100_000.0, **champion):
    return arena.create_experiment(db, name="Test arena", champion_config=champion, challengers=challengers,
                                   initial_cash=cash, now=START)


def step(db, experiment, at, prices, evaluator, *, bars=None, **more):
    found = arena.step_experiment(db, experiment["id"], as_of_utc=at, bars_by_symbol=bars or {},
                                  quotes_by_symbol={symbol: quote(price, at) for symbol, price in prices.items()},
                                  evaluator=evaluator, **more)
    return {run["label"]: run for run in found["runs"]}


def points(db, table="arena_equity_points"):
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def book(db, experiment, label):
    return next(run for run in arena.get_experiment(db, experiment["id"])["runs"] if run["label"] == label)["latest"]


def compared(db, experiment, label):
    report = arena.build_arena_report(db, experiment["id"])
    return next(item for item in report["challengers"] if item["label"] == label)


def veto(*symbols, spend=0.0):
    return lambda request: {"vetoes": {symbol: "bad news" for symbol in symbols}, "api_spend": spend}


# --------------------------------------------------------------------------- lifecycle

def test_experiment_starts_with_equal_isolated_books_and_stops(temp_db):
    made = create(temp_db, *(challenger(kind) for kind in arena.PRESETS))
    assert made["status"] == "running" and made["started_at"] == "2026-11-30T14:00:00.000000+00:00"
    assert [run["role"] for run in made["runs"]] == ["champion"] + ["challenger"] * 4
    assert {run["latest"]["equity"] for run in made["runs"]} == {100_000.0}
    assert {run["latest"]["as_of_utc"] for run in made["runs"]} == {made["started_at"]}
    champion, news, target, delayed, _ = (run["config"] for run in made["runs"])
    assert not any(champion[flag] for flag in arena.AI_FLAGS) and champion["execution_delay_steps"] == 0
    assert news["ai_enabled"] and news["news_rag_enabled"] and not news["target_advisor_enabled"]
    assert target["ai_enabled"] and target["target_advisor_enabled"] and not target["news_rag_enabled"]
    assert not delayed["ai_enabled"] and delayed["execution_delay_steps"] == news["execution_delay_steps"] == 1

    ended = arena.stop_experiment(temp_db, made["id"], now=STEP)
    assert ended["status"] == "stopped" and {run["status"] for run in ended["runs"]} == {"stopped"}
    assert arena.stop_experiment(temp_db, made["id"], now=STEP + timedelta(days=1))["ended_at"] == ended["ended_at"]
    with pytest.raises(arena.ArenaError, match="not running"):
        step(temp_db, made, STEP, {}, scripted({}))
    assert [item["id"] for item in arena.list_experiments(temp_db, status="stopped")] == [made["id"]]
    assert arena.list_experiments(temp_db, status="running") == []
    assert arena.get_experiment(temp_db, "missing") is None
    with pytest.raises(arena.NotFound):
        arena.stop_experiment(temp_db, "missing")


def test_a_fifth_challenger_is_refused_and_nothing_is_stored(temp_db):
    with pytest.raises(ValueError, match="at most 4"):
        create(temp_db, *(challenger(label=f"c{index}") for index in range(5)))
    assert points(temp_db, "arena_experiments") == points(temp_db, "arena_runs") == points(temp_db) == 0


@pytest.mark.parametrize(("champion", "item", "message"), [
    ({"ai_enabled": True}, challenger(), "Python only"),
    ({"news_rag_enabled": True}, challenger(), "Python only"),
    ({"execution_delay_steps": 1}, challenger(), "must not, delay"),
    ({}, challenger("news_rag", news_rag_enabled=False), "preset fixes"),
    ({}, challenger("delayed_python", execution_delay_steps=0), "delayed_python"),
    ({}, challenger(ai_enabled=True), "follows"),
    ({}, challenger(risk_level="reckless"), "risk_level"),
    ({}, challenger(promote_automatically=True), "Unknown configuration keys"),
    ({}, challenger("autopilot"), "Unknown challenger kind"),
    ({}, challenger(overrides={"api_key": "abc"}), "credentials"),
    ({}, challenger(overrides={"note": "ask owner@example.com"}), "credentials"),
    ({}, challenger(label="Champion"), "own label"),
])
def test_unsafe_or_unclear_configurations_are_refused(temp_db, champion, item, message):
    with pytest.raises(ValueError, match=message):
        create(temp_db, item, **champion)
    assert points(temp_db, "arena_experiments") == 0


def test_books_survive_a_restart_between_steps(temp_db):
    made = create(temp_db, challenger("delayed_python"))
    later = STEP + timedelta(minutes=5)
    plan = scripted({STEP: reply([entry("AAA", 100)])})
    first = step(temp_db, made, STEP, {"AAA": 100.0}, plan)
    assert [fill["symbol"] for fill in first["Champion"]["executed_trades"]] == ["AAA"]
    assert first["delayed_python"]["executed_trades"] == []
    # Nothing is kept in memory: the second step rebuilds holdings, stops and the waiting buy from SQLite.
    second = step(temp_db, made, later, {"AAA": 101.0}, plan)
    assert [fill["price"] for fill in second["delayed_python"]["executed_trades"]][0] > 101.0
    held = book(temp_db, made, "Champion")["positions"][0]
    assert held["quantity"] == 100 and held["stop_price"] == pytest.approx(held["entry_price"] - 5)
    assert held["min_hold_until"] == "2026-12-01T15:00:00.000000+00:00"
    assert compared(temp_db, made, "delayed_python")["divergence"]["open"] == []      # late, but the same trade
    assert points(temp_db) == 6
    with pytest.raises(arena.ArenaError, match="not after the last"):
        step(temp_db, made, later, {"AAA": 101.0}, plan)
    assert points(temp_db) == 6


def test_a_whole_experiment_writes_the_three_arena_tables_and_nothing_else(temp_db):
    def others():
        with closing(sqlite3.connect(temp_db)) as connection:
            names = [name for name, in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                     if not name.startswith("arena_")]
            return {name: connection.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}
    before = others()
    assert {"paper_orders", "paper_accounts", "paper_automation_runs", "automation_run_settings"} <= before.keys()
    made = create(temp_db, challenger("news_rag"), challenger("target_advisor"))
    run_days(temp_db, made, 3, spend=0.1)
    arena.build_arena_report(temp_db, made["id"])
    arena.stop_experiment(temp_db, made["id"], now=STEP + timedelta(days=9))
    assert others() == before and points(temp_db) == 12


def test_the_default_evaluator_is_the_multi_sleeve_allocator(temp_db, monkeypatch):
    seen = []

    def evaluate_portfolio(**inputs):
        seen.append(inputs)
        return reply()
    monkeypatch.setattr(backend, "multi_sleeve", SimpleNamespace(
        evaluate_portfolio=evaluate_portfolio, resolve_config=lambda risk, overrides: (risk, overrides)), raising=False)
    made = create(temp_db, challenger(risk_level="aggressive", overrides={"max_positions": 3}))
    step(temp_db, made, STEP, {}, None)
    assert [inputs["config"] for inputs in seen] == [("balanced", None), ("aggressive", {"max_positions": 3})]
    assert seen[0].keys() == {"as_of", "bars_by_symbol", "equity", "cash", "open_positions", "working_buy_risk", "config",
                              "event_statuses", "adverse_news"}


def test_a_changed_champion_stops_the_experiment(temp_db):
    made = create(temp_db, challenger())
    with closing(sqlite3.connect(temp_db)) as connection, connection:
        connection.execute("UPDATE arena_runs SET config_json=json_set(config_json, '$.risk_level', 'aggressive') "
                           "WHERE role='champion'")
    with pytest.raises(arena.ArenaError, match="stay frozen"):
        step(temp_db, made, STEP, {}, scripted({}))


# --------------------------------------------------------------------------- one snapshot, no look-ahead

def test_every_run_sees_the_same_snapshot_even_when_one_tampers_with_it(temp_db):
    made = create(temp_db, challenger("news_rag"), challenger())
    seen, asked = [], []
    bars = {"AAA": [{"timestamp": "2026-11-30T14:30:00Z", "open": 100, "high": 101, "low": 99, "close": 100, "volume": 5}]}
    news = {"AAA": {"verdict": "adverse", "as_of_utc": "2026-11-30T14:59:00Z"}}

    def evaluate(**inputs):
        seen.append(json.dumps([inputs[key] for key in ("as_of", "bars_by_symbol", "event_statuses", "adverse_news")],
                               default=str))
        inputs["bars_by_symbol"]["AAA"][0]["close"] = 1.0
        inputs["adverse_news"].clear()
        inputs["config"]["ai_enabled"] = "changed"
        return reply([entry("AAA", 10)])

    def hook(request):
        asked.append(request["bars_by_symbol"]["AAA"][0]["close"])
        return {}
    found = step(temp_db, made, STEP, {"AAA": 100.0}, evaluate, bars=bars, event_statuses={"AAA": {"status": "clear"}},
                 adverse_news=news, challenger_hook=hook)
    assert len(seen) == 3 and len(set(seen)) == 1 and asked == [100]
    assert len({run["snapshot_id"] for run in found.values()}) == 1
    assert news["AAA"]["verdict"] == "adverse" and bars["AAA"][0]["close"] == 100


@pytest.mark.parametrize("more", [
    {"bars_by_symbol": {"AAA": [{"timestamp": "2026-11-30T15:05:00Z", "open": 1, "high": 1, "low": 1, "close": 1}]}},
    {"quotes_by_symbol": {"AAA": quote(100, STEP + timedelta(seconds=10))}},
    {"adverse_news": {"AAA": {"articles": [{"published_utc": "2026-11-30T15:10:00Z"}]}}},
])
def test_inputs_from_the_future_are_refused(temp_db, more):
    made = create(temp_db, challenger())
    inputs = {"bars_by_symbol": {}, "quotes_by_symbol": {}, **more}
    with pytest.raises(arena.ArenaError, match="after the step"):
        arena.step_experiment(temp_db, made["id"], as_of_utc=STEP, evaluator=scripted({}), **inputs)
    assert points(temp_db) == 2


def test_a_veto_frees_cash_for_a_later_trade_the_champion_cannot_afford(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0), cash=10_000.0)
    later = STEP + timedelta(minutes=5)
    plan = scripted({STEP: reply([entry("AAA", 95)]), later: reply([entry("BBB", 90)])})
    prices = {"AAA": 100.0, "BBB": 100.0}
    first = step(temp_db, made, STEP, prices, plan, challenger_hook=veto("AAA"))
    assert first["news_rag"]["cash"] == 10_000.0 and first["news_rag"]["executed_trades"] == []
    assert first["news_rag"]["skipped_decisions"] == [{"symbol": "AAA", "side": "buy", "reason": "vetoed: bad news"}]
    second = step(temp_db, made, later, prices, plan, challenger_hook=veto())
    assert second["news_rag"]["executed_trades"][0]["quantity"] == 90
    champion = second["Champion"]["executed_trades"]
    assert [(fill["symbol"], fill["quantity"], fill["wanted"]) for fill in champion] == [("BBB", 4, 90)]
    assert {held["symbol"] for held in book(temp_db, made, "Champion")["positions"]} == {"AAA", "BBB"}
    assert {held["symbol"] for held in book(temp_db, made, "news_rag")["positions"]} == {"BBB"}


# --------------------------------------------------------------------------- fills and stops

def test_fills_pay_the_spread_slippage_and_fees_and_equity_adds_up(temp_db):
    made = create(temp_db, challenger())
    later = STEP + timedelta(days=2)
    plan = scripted({STEP: reply([entry("AAA", 100)]), later: reply(sells=[{"symbol": "AAA", "reason": "rank_exit"}])})
    bought = step(temp_db, made, STEP, {"AAA": 100.0}, plan)["Champion"]
    price = bought["executed_trades"][0]["price"]
    assert price == pytest.approx(max(100.01 * 1.0001, 100 + costs.fill_friction("AAA", 100.0, STEP)))
    assert bought["cash"] == pytest.approx(100_000 - 100 * price)
    assert bought["equity"] == pytest.approx(bought["cash"] + 100 * 100.0)
    sold = step(temp_db, made, later, {"AAA": 110.0}, plan)["Champion"]
    fill = sold["executed_trades"][0]
    assert fill["closed"] and fill["fees"] > 0 and fill["price"] < 109.99
    assert sold["equity"] == sold["cash"] == pytest.approx(100_000 + fill["net_pnl"], abs=1e-4)
    assert fill["net_pnl"] == pytest.approx(100 * (fill["price"] - price) - fill["fees"], abs=1e-3)


@pytest.mark.parametrize(("changes", "at", "reason"), [
    ({"quote_time_ms": int(STEP.timestamp() * 1000) - 60_000}, STEP, "stale_quote"),
    ({"bid": 99.0, "ask": 101.0}, STEP, "spread_pct_too_wide"),
    ({"bid": None}, STEP, "one_sided_quote"),
    ({"delay_minutes": 15}, STEP, "delayed_quote"),
    ({}, STEP + timedelta(hours=9), "market_closed"),
])
def test_no_buy_without_a_fresh_tight_quote_in_the_session(temp_db, changes, at, reason):
    made = create(temp_db, challenger())
    found = arena.step_experiment(temp_db, made["id"], as_of_utc=at, bars_by_symbol={},
                                  quotes_by_symbol={"AAA": quote(100, at, **changes)},
                                  evaluator=scripted({at: reply([entry("AAA", 10)])}))
    for run in found["runs"]:
        assert run["executed_trades"] == [] and run["cash"] == 100_000
        assert [skip["reason"] for skip in run["skipped_decisions"]] == [reason]


def test_an_exit_waits_for_a_usable_quote_instead_of_inventing_a_fill(temp_db):
    made = create(temp_db, challenger())
    sell_at, retry = STEP + timedelta(days=1), STEP + timedelta(days=1, minutes=5)
    plan = scripted({STEP: reply([entry("AAA", 10)]),
                     sell_at: reply(sells=[{"symbol": "AAA", "reason": "adverse_news"}])})
    step(temp_db, made, STEP, {"AAA": 100.0}, plan)
    waiting = step(temp_db, made, sell_at, {}, plan)["Champion"]
    assert waiting["executed_trades"] == [] and waiting["unpriced"] == ["AAA"]
    assert waiting["skipped_decisions"] == [{"symbol": "AAA", "side": "sell", "reason": "no_usable_quote"}]
    assert [fill["reason"] for fill in step(temp_db, made, retry, {"AAA": 99.0}, plan)["Champion"]["executed_trades"]] \
        == ["adverse_news"]


def test_minimum_hold_blocks_churn_but_never_a_stop_or_bad_news(temp_db):
    made = create(temp_db, challenger())
    at = [STEP + timedelta(minutes=5 * index) for index in range(4)]
    plan = scripted({at[0]: reply([entry("AAA", 10), entry("BBB", 10), entry("CCC", 10)]),
                     at[1]: reply(sells=[{"symbol": "AAA", "reason": "rank_exit"}, {"symbol": "BBB", "reason": "adverse_news"}])})
    step(temp_db, made, at[0], dict.fromkeys(("AAA", "BBB", "CCC"), 100.0), plan)
    second = step(temp_db, made, at[1], {"AAA": 100.0, "BBB": 100.0, "CCC": 94.0}, plan)["Champion"]
    assert [(fill["symbol"], fill["reason"]) for fill in second["executed_trades"]] == [
        ("CCC", "hard_stop"), ("BBB", "adverse_news")]
    assert second["skipped_decisions"] == [{"symbol": "AAA", "side": "sell", "reason": "minimum_hold"}]


def daily(day, low, high=101.0, opened=100.0, close=100.0):
    return {"timestamp": session_bounds(day)[0].isoformat(), "open": opened, "high": high, "low": low, "close": close,
            "volume": 1000}


def test_bar_stops_ignore_the_time_before_the_entry_and_catch_a_touch_between_steps(temp_db):
    made = create(temp_db, challenger())
    monday, tuesday = STEP.date(), STEP.date() + timedelta(days=1)
    friday = datetime(2026, 11, 27).date()
    plan = scripted({STEP: reply([entry("AAA", 10)])})
    # Monday's own bar had already traded at 90 before the entry: no stop.
    before = {"AAA": [daily(friday, 99), daily(monday, 90)]}
    later = STEP + timedelta(hours=1)
    step(temp_db, made, STEP, {"AAA": 100.0}, plan, bars=before)
    assert step(temp_db, made, later, {"AAA": 100.0}, plan, bars=before)["Champion"]["executed_trades"] == []
    # Tuesday's forming bar touched the stop although the current quote is above it: filled at the stop less costs.
    after = {"AAA": [*before["AAA"], daily(tuesday, 94.0)]}
    fill = step(temp_db, made, STEP + timedelta(days=1), {"AAA": 99.0}, plan, bars=after)["Champion"]["executed_trades"][0]
    stop = max(100.01 * 1.0001, 100 + costs.fill_friction("AAA", 100.0, STEP)) - 5
    assert fill["reason"] == "hard_stop" and fill["price"] == pytest.approx(stop - costs.fill_friction("AAA", stop, STEP), abs=1e-4)


def test_a_stop_moves_only_after_a_completed_bar(temp_db):
    made = create(temp_db, challenger())
    days = [day for day in (datetime(2026, 11, 2).date() + timedelta(days=index) for index in range(40)) if session_bounds(day)]
    history = [daily(day, 99.0) for day in days if day <= STEP.date()]
    plan = scripted({STEP: reply([entry("AAA", 10)])})
    step(temp_db, made, STEP, {"AAA": 100.0}, plan, bars={"AAA": history})
    tuesday = STEP + timedelta(days=1)
    rally = [*history, daily(tuesday.date(), 100.0, high=112.0, close=111.0)]
    step(temp_db, made, tuesday, {"AAA": 111.0}, plan, bars={"AAA": rally})
    first = book(temp_db, made, "Champion")["positions"][0]["stop_price"]
    assert first == pytest.approx(95.02, abs=0.05)                       # Tuesday is still forming
    wednesday = tuesday + timedelta(days=1)
    following = [*rally, daily(wednesday.date(), 110.0, high=111.5, opened=111.0, close=111.0)]
    step(temp_db, made, wednesday, {"AAA": 111.0}, plan, bars={"AAA": following})
    assert book(temp_db, made, "Champion")["positions"][0]["stop_price"] > 100.0


def test_the_defensive_fund_is_held_at_its_target_and_never_takes_an_entrys_cash(temp_db):
    made = create(temp_db, challenger(), cash=10_000.0)

    def fund(quantity):
        return {"symbol": "SGOV", "target_weight": 0.5, "quantity": quantity, "entry_price": 100.0}
    at = [STEP + timedelta(days=index) for index in range(2)]
    plan = scripted({at[0]: reply([entry("AAA", 60)], fund=fund(60)), at[1]: reply(fund=fund(10))})
    prices = {"AAA": 100.0, "SGOV": 100.0}
    first = step(temp_db, made, at[0], prices, plan)["Champion"]["executed_trades"]
    assert [(fill["symbol"], fill["quantity"]) for fill in first] == [("AAA", 60), ("SGOV", 39)]
    second = step(temp_db, made, at[1], prices, plan)["Champion"]["executed_trades"]
    assert [(fill["side"], fill["quantity"], fill["reason"]) for fill in second] == [("sell", 29, "defensive_rebalance")]


# --------------------------------------------------------------------------- skipped winners and avoided losses

def test_skipped_winners_and_avoided_losses_use_the_champions_own_outcome(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    end = STEP + timedelta(days=2)
    plan = scripted({STEP: reply([entry("WIN", 100), entry("LOSE", 50, 20.0), entry("OPEN", 10), entry("BOTH", 10)]),
                     end: reply(sells=[{"symbol": "WIN", "reason": "rank_exit"}, {"symbol": "LOSE", "reason": "rank_exit"}]
                                )})
    champion_only = scripted({STEP: reply([entry("WIN", 100), entry("LOSE", 50, 20.0), entry("OPEN", 10), entry("BOTH", 10)])})

    def evaluate(**inputs):
        planned = plan if "WIN" in inputs["open_positions"] or inputs["as_of"] == STEP else champion_only
        return planned(**inputs)
    step(temp_db, made, STEP, dict.fromkeys(("WIN", "LOSE", "OPEN", "BOTH"), 100.0), evaluate,
         challenger_hook=veto("WIN", "LOSE", "OPEN"))
    found = compared(temp_db, made, "news_rag")["divergence"]
    assert {item["symbol"] for item in found["open"]} == {"WIN", "LOSE", "OPEN"}
    assert {item["reason"] for item in found["open"]} == {"vetoed: bad news"}

    closed = step(temp_db, made, end, {"WIN": 110.0, "LOSE": 90.0, "OPEN": 105.0, "BOTH": 100.0}, evaluate,
                  challenger_hook=veto())["Champion"]["executed_trades"]
    net = {fill["symbol"]: fill["net_pnl"] for fill in closed}
    assert net["WIN"] > 990 and net["LOSE"] < -500
    found = compared(temp_db, made, "news_rag")["divergence"]
    assert found["closed"]["skipped_winners"] == {"count": 1, "dollars": pytest.approx(net["WIN"], abs=1e-3)}
    assert found["closed"]["avoided_losses"] == {"count": 1, "dollars": pytest.approx(-net["LOSE"], abs=1e-3)}
    assert found["open_at_mark"]["skipped_winners"]["count"] == 1 and found["open"][0]["symbol"] == "OPEN"
    assert found["skipped_winners"]["count"] == 2 and found["avoided_losses"]["count"] == 1
    assert found["added_winners"]["count"] == found["added_losers"]["count"] == 0


def test_an_entry_only_the_challenger_made_and_a_late_entry_are_attributed(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0), cash=10_000.0)
    at = [STEP + timedelta(minutes=5 * index) for index in range(3)]
    plan = scripted({at[0]: reply([entry("AAA", 99)]), at[1]: reply([entry("BBB", 40), entry("AAA", 40)])})
    step(temp_db, made, at[0], {"AAA": 100.0, "BBB": 1000.0}, plan, challenger_hook=veto("AAA"))
    # The Champion has no cash for one share of BBB. The challenger buys BBB and now also AAA.
    step(temp_db, made, at[1], {"AAA": 102.0, "BBB": 100.0}, scripted({at[1]: lambda inputs: (
        reply([entry("BBB", 40), entry("AAA", 40)]) if not inputs["open_positions"] else reply())}), challenger_hook=veto())
    step(temp_db, made, at[2], {"AAA": 102.0, "BBB": 104.0}, plan, challenger_hook=veto())
    found = compared(temp_db, made, "news_rag")["divergence"]
    assert [(item["kind"], item["symbol"]) for item in found["open"]] == [("added", "BBB")]
    assert found["open_at_mark"]["added_winners"]["dollars"] == pytest.approx(160, abs=3)
    assert [(item["symbol"], item["resolved"]) for item in found["recent"]] == [("AAA", "entered_later")]
    assert found["closed"]["skipped_winners"]["dollars"] == pytest.approx(99 * 2, abs=3)


# --------------------------------------------------------------------------- hook faults stay with their challenger

@pytest.mark.thread
def test_a_failing_slow_or_capped_hook_leaves_every_other_run_alone(temp_db):
    made = create(temp_db, challenger("news_rag", "fails", execution_delay_steps=0),
                  challenger("news_rag", "hangs", execution_delay_steps=0),
                  challenger("news_rag", "capped", execution_delay_steps=0, daily_api_spend_cap=0),
                  challenger("news_rag", "works", execution_delay_steps=0))
    release = threading.Event()

    def hook(request):
        if request["label"] == "fails":
            raise RuntimeError("provider down")
        if request["label"] == "hangs":
            release.wait(20)
        return {"api_spend": 0.02}
    plan = scripted({STEP: reply([entry("AAA", 10)]), STEP + timedelta(minutes=5): reply([entry("BBB", 10)])})
    try:
        found = step(temp_db, made, STEP, {"AAA": 100.0}, plan, challenger_hook=hook, hook_timeout_seconds=0.3)
        assert {label: (run["hook"] or {}).get("status") for label, run in found.items()} == {
            "Champion": None, "fails": "failed", "hangs": "timeout", "capped": "spend_cap", "works": "ok"}
        assert found["fails"]["hook"]["error"] == "RuntimeError"
        for label in ("fails", "hangs", "capped"):            # a failed model call never creates a position
            assert found[label]["executed_trades"] == [] and found[label]["cash"] == 100_000
        assert found["Champion"]["executed_trades"][0]["quantity"] == found["works"]["executed_trades"][0]["quantity"] == 10
        assert found["Champion"]["decision_ms"] < 250 <= found["hangs"]["decision_ms"]
        # The stuck call is not repeated, and its late answer is never used.
        again = step(temp_db, made, STEP + timedelta(minutes=5), {"AAA": 100.0, "BBB": 100.0}, plan, challenger_hook=hook,
                     hook_timeout_seconds=0.3)
        assert again["hangs"]["hook"]["status"] == "busy" and again["Champion"]["executed_trades"][0]["symbol"] == "BBB"
    finally:
        release.set()
    metrics = {item["label"]: item["metrics"] for item in arena.build_arena_report(temp_db, made["id"])["challengers"]}
    assert metrics["works"]["api_spend"] == pytest.approx(0.04) and metrics["fails"]["api_spend"] == 0
    assert metrics["hangs"]["reviews"] == {"needed": 2, "failed": 2, "timed_out": 1}


@pytest.mark.parametrize("answer", [None, [], {"entries": [entry("CCC", 5)]}, {"api_spend": -1}, {"vetoes": ["AAA"]}])
def test_a_hook_cannot_add_orders_or_answer_outside_its_contract(temp_db, answer):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    run = step(temp_db, made, STEP, {"AAA": 100.0, "CCC": 100.0}, scripted({STEP: reply([entry("AAA", 10)])}),
               challenger_hook=lambda request: answer)["news_rag"]
    assert run["hook"]["status"] == "failed" and run["hook"]["error"].startswith("invalid_reply")
    assert run["executed_trades"] == [] and run["cash"] == 100_000


def test_without_a_hook_an_ai_challenger_says_so_and_buys_nothing(temp_db):
    made = create(temp_db, challenger("news_rag"))
    run = step(temp_db, made, STEP, {"AAA": 100.0}, scripted({STEP: reply([entry("AAA", 10)])}))["news_rag"]
    assert run["hook"]["status"] == "unavailable" and run["skipped_decisions"][0]["reason"] == "review_unavailable"


def test_a_challengers_evaluator_error_is_its_own_but_the_champions_ends_the_step(temp_db):
    made = create(temp_db, challenger(risk_level="aggressive"), challenger(label="fine"))

    def evaluate(broken):
        def run(**inputs):
            if inputs["config"]["risk_level"] == broken:
                raise ZeroDivisionError("bad parameter")
            return reply([entry("AAA", 10)])
        return run
    found = step(temp_db, made, STEP, {"AAA": 100.0}, evaluate("aggressive"))
    assert found["custom"]["evaluator_error"] == "ZeroDivisionError: bad parameter"
    assert found["custom"]["executed_trades"] == []
    assert len(found["Champion"]["executed_trades"]) == len(found["fine"]["executed_trades"]) == 1
    assert compared(temp_db, made, "custom")["divergence"]["open"][0]["reason"] == "evaluator_failed"
    before = points(temp_db)
    with pytest.raises(ZeroDivisionError):
        step(temp_db, made, STEP + timedelta(minutes=5), {"AAA": 100.0}, evaluate("balanced"))
    assert points(temp_db) == before


@pytest.mark.parametrize("broken", [
    {"entries": [{"symbol": "AAA", "sleeve": "momentum", "quantity": 1.5, "stop_distance": 5, "exit_profile": PROFILE}]},
    {"entries": [{"symbol": "AAA", "sleeve": "momentum", "quantity": 1, "exit_profile": PROFILE}]},
    {"entries": [{"symbol": "AAA", "sleeve": "momentum", "quantity": 1, "stop_distance": 5}]},
    {"exits": [{"symbol": "ZZZ", "reason": "rank_exit"}]}, {"open_stop_risk_pct": math.nan}, {"entries": None},
])
def test_a_reply_outside_the_evaluator_contract_is_an_error_not_a_guess(temp_db, broken):
    made = create(temp_db, challenger())
    with pytest.raises(arena.ArenaError):
        step(temp_db, made, STEP, {"AAA": 100.0}, scripted({STEP: {**reply(), **broken}}))
    assert points(temp_db) == 2


def test_a_stop_during_a_slow_step_wins(temp_db):
    made = create(temp_db, challenger("news_rag"))

    def hook(request):
        arena.stop_experiment(temp_db, made["id"], now=STEP)
        return {}
    with pytest.raises(arena.ArenaError, match="not recorded"):
        step(temp_db, made, STEP, {"AAA": 100.0}, scripted({STEP: reply([entry("AAA", 10)])}), challenger_hook=hook)
    assert points(temp_db) == 2


# --------------------------------------------------------------------------- the target advisor's bounds

def test_a_proposed_target_is_clamped_and_never_touches_the_stop(temp_db):
    made = create(temp_db, challenger("target_advisor"))
    days = [day for day in (datetime(2026, 11, 2).date() + timedelta(days=index) for index in range(30)) if session_bounds(day)]
    history = {"AAA": [daily(day, 99.0) for day in days if day <= STEP.date()]}
    aimed = {**PROFILE, "target_atr": 2.0}
    later = STEP + timedelta(minutes=5)
    plan = scripted({STEP: reply([entry("AAA", 10, exit_profile=aimed)])})
    asked = []

    def hook(request):
        asked.append(request["positions"]["AAA"])
        return {"targets": {"AAA": {"proposed_target": 500.0, "rationale": "to the moon"}}, "api_spend": 0.01}
    first = step(temp_db, made, STEP, {"AAA": 100.0}, plan, bars=history, challenger_hook=hook)
    assert first["target_advisor"]["hook"]["status"] == "not_needed" and not asked       # its buys need no review
    assert first["target_advisor"]["executed_trades"][0]["quantity"] == 10
    before = book(temp_db, made, "target_advisor")["positions"][0]
    result = step(temp_db, made, later, {"AAA": 100.5}, plan, bars=history, challenger_hook=hook)["target_advisor"]
    after = book(temp_db, made, "target_advisor")["positions"][0]
    policy, atr = exits.target_adjustment_policy("swing"), asked[0]["atr"]
    assert result["hook"]["target_results"]["AAA"]["applied"]
    assert before["target"] < after["target"] <= before["target"] + policy.max_step_atr * atr + 1e-3
    assert after["stop_price"] == before["stop_price"]
    assert book(temp_db, made, "Champion")["positions"][0]["target"] == before["target"]
    reached = step(temp_db, made, later + timedelta(minutes=5), {"AAA": after["target"] + 1}, plan, bars=history)
    assert [fill["reason"] for fill in reached["target_advisor"]["executed_trades"]] == ["take_profit"]
    assert reached["Champion"]["executed_trades"] == []


@pytest.mark.thread
def test_the_ready_made_hook_vetoes_on_judged_adverse_news_only(temp_db):
    calls, looked = [], []

    def retriever(db, *, symbol, as_of_utc):
        looked.append((symbol, as_of_utc))
        article = {"published_utc": "2026-11-30T14:00:00Z", "title": f"{symbol} headline", "snippet": "text"}
        return {"articles": [] if symbol == "QUIET" else [article]}

    async def ask(task, *, instructions, payload, schema):
        calls.append((task, payload["symbol"]))
        if payload["symbol"] == "DOWN":
            return SimpleNamespace(output=None, est_cost_usd=0.001)
        effect = "adverse" if payload["symbol"] == "BAD" else "favorable"
        from backend.news import HORIZONS, REASONS
        return SimpleNamespace(est_cost_usd=0.002, output=schema(material=True, reason=list(REASONS)[0],
                                                                  horizon=list(HORIZONS)[0], effect=effect))
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    symbols = ("BAD", "GOOD", "DOWN", "QUIET")
    run = step(temp_db, made, STEP, dict.fromkeys(symbols, 100.0), scripted({STEP: reply([entry(s, 10) for s in symbols])}),
               challenger_hook=arena.tier2_hook(temp_db, ask=ask, retriever=retriever))["news_rag"]
    assert {fill["symbol"] for fill in run["executed_trades"]} == {"GOOD", "QUIET"}
    assert {skip["symbol"]: skip["reason"].split(" (")[0] for skip in run["skipped_decisions"]} == {
        "BAD": "vetoed: material adverse news", "DOWN": "review_unavailable"}
    assert {task for task, _ in calls} == {"held_news"} and len(calls) == 3
    assert {at for _, at in looked} == {"2026-11-30T15:00:00.000000+00:00"}
    assert run["hook"]["api_spend"] == pytest.approx(0.005)
    assert arena.build_arena_report(temp_db, made["id"])["challengers"][0]["metrics"]["reviews"]["failed"] == 1


# --------------------------------------------------------------------------- report

def sessions(count):
    days, day = [], STEP.date()
    while len(days) < count:
        if session_bounds(day):
            days.append(session_bounds(day)[0] + timedelta(minutes=30))
        day += timedelta(days=1)
    return days


def run_days(db, made, count, *, spend=0.0, winner="challenger"):
    """The Champion holds AAA, which wobbles sideways; the news challenger vetoes it and holds BBB, which rises."""
    days = sessions(count)

    def evaluate(**inputs):
        good, flat = ("BBB", "AAA") if winner == "challenger" else ("AAA", "BBB")
        mine = good if inputs["config"]["ai_enabled"] else flat
        return reply([] if inputs["open_positions"] else [entry(mine, 100, 50.0)])
    for index, at in enumerate(days):
        step(db, made, at, {"AAA": 100.0 + index % 2, "BBB": 100.0 + index + index % 3 / 2}, evaluate,
             challenger_hook=lambda request: {"api_spend": spend})
    return days


def test_paired_returns_and_the_human_only_gate(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    run_days(temp_db, made, 3, spend=0.5)
    early = arena.build_arena_report(temp_db, made["id"])
    assert early["promotion"]["recommendation"] == "insufficient_data"
    assert early["promotion"]["autonomous_promotion_allowed"] is False
    assert "3 matched trading days" in early["promotion"]["reasons"][0]
    item = early["challengers"][0]
    assert item["paired"]["matched_days"] == 3 and item["metrics"]["api_spend"] == 0.5       # one review, on the entry day
    assert item["paired"]["cost_adjusted_net_delta"] == pytest.approx(item["paired"]["net_pnl_delta"] - 0.5)

    # The published differences follow from the stored points alone.
    with closing(sqlite3.connect(temp_db)) as connection:
        curves = {role: [row[0] for row in connection.execute(
            """SELECT equity FROM arena_equity_points p JOIN arena_runs r ON r.id=p.arena_run_id WHERE role=?
               ORDER BY as_of_utc""", (role,))] for role in ("champion", "challenger")}
    returns = {role: [b / a - 1 for a, b in zip(curve, curve[1:])] for role, curve in curves.items()}
    gross = [a - b for a, b in zip(returns["challenger"], returns["champion"])]
    net = [gross[0] - 0.5 / 100_000, *gross[1:]]
    mean = sum(net) / 3
    deviation = math.sqrt(sum((value - mean) ** 2 for value in net) / 2)
    assert item["paired"]["mean_daily_diff_bps"] == pytest.approx(1e4 * sum(gross) / 3)
    assert item["paired"]["mean_daily_diff_net_of_api_bps"] == pytest.approx(1e4 * mean)
    assert item["paired"]["t_stat"] == pytest.approx(mean / deviation * math.sqrt(3))
    assert item["paired"]["win_day_rate_pct"] == pytest.approx(100 * sum(value > 0 for value in net) / 3)


def test_ready_for_review_needs_enough_days_a_net_gain_and_no_worse_drawdown(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    run_days(temp_db, made, arena.MIN_MATCHED_DAYS)
    report = arena.build_arena_report(temp_db, made["id"])
    item = report["challengers"][0]
    assert item["promotion"]["recommendation"] == report["promotion"]["recommendation"] == "ready_for_human_review"
    assert all(check["passed"] for check in item["promotion"]["checks"])
    assert report["promotion"]["autonomous_promotion_allowed"] is item["promotion"]["autonomous_promotion_allowed"] is False
    champion, mine = report["champion"]["metrics"], item["metrics"]
    assert mine["total_return_pct"] == pytest.approx(100 * mine["net_pnl"] / 100_000) and mine["net_pnl"] > 1500
    assert mine["trading_days"] == champion["steps"] == arena.MIN_MATCHED_DAYS and mine["sharpe"] > 0
    assert 0 < mine["average_open_stop_risk_pct"] <= mine["peak_open_stop_risk_pct"] < 6
    assert mine["p95_decision_ms"] >= 0 and mine["mean_decision_ms"] >= 0 and mine["turnover_dollars"] > 9_000
    # Nothing about the experiment or the Champion moved.
    assert arena.get_experiment(temp_db, made["id"])["champion_config"] == made["champion_config"]


def test_a_worse_challenger_keeps_the_champion(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    run_days(temp_db, made, arena.MIN_MATCHED_DAYS, winner="champion")
    promotion = arena.build_arena_report(temp_db, made["id"])["challengers"][0]["promotion"]
    assert promotion["recommendation"] == "hold_champion" and promotion["reasons"]


def test_api_spend_can_turn_a_small_gain_into_a_loss(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0, daily_api_spend_cap=10_000))
    run_days(temp_db, made, arena.MIN_MATCHED_DAYS, spend=5_000.0)
    item = arena.build_arena_report(temp_db, made["id"])["challengers"][0]
    assert item["paired"]["net_pnl_delta"] > 0 > item["paired"]["cost_adjusted_net_delta"]
    assert item["paired"]["mean_daily_diff_bps"] > 0 > item["paired"]["mean_daily_diff_net_of_api_bps"]
    assert item["promotion"]["recommendation"] == "hold_champion"


def test_unanswered_reviews_are_no_evidence_about_the_model(temp_db):
    made = create(temp_db, challenger("news_rag", execution_delay_steps=0))
    for at in sessions(arena.MIN_MATCHED_DAYS):
        step(temp_db, made, at, {"AAA": 100.0}, lambda **inputs: reply([entry("AAA", 1)]))      # no hook is configured
    promotion = arena.build_arena_report(temp_db, made["id"])["challengers"][0]["promotion"]
    assert promotion["recommendation"] == "insufficient_data" and "0 of 20 reviews" in promotion["reasons"][0]


def test_a_new_experiment_reports_no_numbers_it_does_not_have(temp_db):
    made = create(temp_db, challenger())
    report = arena.build_arena_report(temp_db, made["id"])
    paired, metrics = report["challengers"][0]["paired"], report["champion"]["metrics"]
    assert paired["matched_days"] == 0 and paired["t_stat"] is paired["information_ratio"] is None
    assert paired["mean_daily_diff_net_of_api_bps"] is metrics["sharpe"] is metrics["p95_decision_ms"] is None
    assert report["promotion"]["recommendation"] == "insufficient_data"
    json.dumps(report, allow_nan=False)


# --------------------------------------------------------------------------- routes

@pytest.fixture
def http(temp_db):
    app = FastAPI()
    app.state.feed = SimpleNamespace(db_path=temp_db)
    app.include_router(arena_routes.router)
    auth._failures.clear()
    return TestClient(app, base_url="http://127.0.0.1:8001")


def account(db, login):
    owner = auth.create_account(db, auth.SignUp(display_name=login, login=login, password="Rudder!Lake7"))["id"]
    return owner, auth.create_session(db, owner)[0]


BODY = {"name": "Quarter one", "champion_config": {}, "challengers": [{"kind": "news_rag"}, {"kind": "delayed_python"}]}


def test_routes_create_read_report_and_stop_without_any_order(http, temp_db):
    assert http.get("/api/arena/report").status_code == 404
    owner, token = account(temp_db, "arena-owner")
    http.cookies.set(auth.COOKIE_NAME, token)
    made = http.post("/api/arena/experiments", json={**BODY, "profile_id": owner})
    assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
    path = f"/api/arena/experiments/{made.json()['id']}"
    listed = http.get("/api/arena/experiments")
    assert [item["id"] for item in listed.json()["experiments"]] == [made.json()["id"]]
    assert listed.headers["cache-control"] == "no-store"
    assert len(http.get(path).json()["runs"]) == 3 and http.get("/api/arena/experiments/none").status_code == 404
    report = http.get("/api/arena/report")
    assert report.json()["experiment"]["id"] == made.json()["id"] and report.headers["cache-control"] == "no-store"
    assert report.json()["promotion"]["autonomous_promotion_allowed"] is False
    assert http.get("/api/arena/report", params={"experiment_id": "none"}).status_code == 404
    assert http.post(f"{path}/stop").json()["status"] == "stopped"           # the signed-in account is enough
    assert http.post("/api/arena/experiments/none/stop").status_code == 404
    for text in (made.text, listed.text, report.text):
        assert owner not in text and "arena-owner" not in text


def test_writes_need_the_profiles_own_session(http, temp_db):
    owner, _ = account(temp_db, "arena-owner")
    other, token = account(temp_db, "someone-else")
    made = create(temp_db, challenger())
    stop = f"/api/arena/experiments/{made['id']}/stop"
    unknown = "00000000-0000-4000-8000-00000000dead"

    def both(profile):
        body = {} if profile is None else {"profile_id": profile}
        return {http.post("/api/arena/experiments", json={**BODY, **body}).status_code, http.post(stop, json=body).status_code}
    assert both(None) == {401} and both(owner) == {401} and both(unknown) == {404}
    http.cookies.set(auth.COOKIE_NAME, token)
    assert both(owner) == {403} and both(unknown) == {404}
    assert points(temp_db, "arena_experiments") == 1
    assert arena.get_experiment(temp_db, made["id"])["status"] == "running"
    http.cookies.clear()
    assert http.post(stop, json={"profile_id": DEFAULT_PROFILE_ID}).status_code == 200      # a profile without a password


def test_another_site_cannot_use_any_route(http, temp_db):
    made = create(temp_db, challenger())
    path = f"/api/arena/experiments/{made['id']}"
    evil = {"Origin": "https://evil.example"}
    for method, url in (("GET", "/api/arena/experiments"), ("GET", path), ("GET", "/api/arena/report"),
                        ("POST", "/api/arena/experiments"), ("POST", f"{path}/stop")):
        body = {**BODY, "profile_id": DEFAULT_PROFILE_ID} if url.endswith("experiments") else {"profile_id": DEFAULT_PROFILE_ID}
        assert http.request(method, url, headers=evil, json=body if method == "POST" else None).status_code == 403
    assert arena.get_experiment(temp_db, made["id"])["status"] == "running"


@pytest.mark.parametrize("change", [
    {"challengers": []}, {"challengers": [{"label": str(index)} for index in range(5)]}, {"live": True},
    {"challengers": [{"config": {"overrides": {"client_secret": "x"}}}]}, {"champion_config": {"ai_enabled": True}},
    {"note": "account number 12345678"}, {"initial_cash": 0},
])
def test_create_route_refuses_bad_bodies(http, temp_db, change):
    made = http.post("/api/arena/experiments", json={**BODY, "profile_id": DEFAULT_PROFILE_ID, **change})
    assert made.status_code == 422
    assert points(temp_db, "arena_experiments") == 0
