"""Standing paper lifecycle, session latches, and version regressions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest

from backend import paper, paper_automation as pa, run_pause, standing, standing_routes, venues, workspace
from backend.tests.test_wave2_automation import trade


OPEN = datetime(2026, 12, 18, 14, 30, tzinfo=UTC)
PROFILE = workspace.DEFAULT_PROFILE_ID


def start(db, book="live", **kwargs):
    return pa.start_automation(db, pa.AutomationStart(legacy_mode=True, symbol="SPY", book=book, mode="sma", **kwargs))["run"]["id"]


def prepare(db, monkeypatch, now=OPEN):
    standing.arm(db)
    monkeypatch.setattr(run_pause, "feasibility", lambda *a, **k: {"outcome": "feasible", "reasons": []})
    standing.checkpoint(db, now)


def order(c, run, side, symbol):
    key = uuid4().hex
    row = paper.submit_order(c, "live", symbol, side, key, 1, None)
    c.execute("""INSERT INTO paper_automation_jobs
        (id,run_id,book,symbol,interval,strategy,candle,cutoff,order_id,status,settings_version)
        VALUES (?,?,'live',?,'1m','sma-crossover-v1',?,?,?,'pending',1)""",
        (key, run, symbol, paper.stamp(OPEN), paper.stamp(OPEN), row["id"]))
    return row["id"]


@pytest.mark.parametrize(("day", "expected"), [
    ("2026-11-27T18:00:00+00:00", "2026-11-30T14:30:00+00:00"),
    ("2026-12-25T15:00:00+00:00", "2026-12-28T14:30:00+00:00"),
    ("2026-03-07T15:00:00+00:00", "2026-03-09T13:30:00+00:00"),
])
def test_closed_session_waits_without_pausing(day, expected):
    now = datetime.fromisoformat(day)
    assert standing.lifecycle_state({"enabled": 1, "paused_at": None}, now) == {
        "state": "waiting_open", "next_open": expected,
    }
    assert standing.lifecycle_state({"enabled": 1, "paused_at": day}, now)["state"] == "paused"


def test_loss_latches_under_contention_preserving_exits_and_other_book(temp_db, monkeypatch):
    other = workspace.create_portfolio(temp_db, PROFILE, workspace.PortfolioSettings(name="Second"))["id"]
    first, second = start(temp_db), start(temp_db, other)
    prepare(temp_db, monkeypatch)
    with paper.transaction(temp_db) as c:
        c.execute("INSERT INTO paper_positions VALUES ('live','QQQ',1,'0')")
        buy, sell = order(c, first, "buy", "SPY"), order(c, first, "sell", "QQQ")
        c.execute("UPDATE paper_accounts SET cash='979' WHERE id='live'")
    barrier = Barrier(2)

    def admit():
        barrier.wait(timeout=5)
        with paper.transaction(temp_db) as c:
            return standing.entry_refusal(c, "live", OPEN + timedelta(minutes=1))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(admit) for _ in range(2)]
        assert [item.result(timeout=5) for item in futures] == [standing.LIMIT_REASON] * 2
    with paper.transaction(temp_db) as c:
        assert c.execute("SELECT status FROM paper_orders WHERE id=?", (buy,)).fetchone()[0] == "rejected"
        assert c.execute("SELECT status FROM paper_orders WHERE id=?", (sell,)).fetchone()[0] == "pending"
        assert c.execute("SELECT status FROM paper_automation_jobs WHERE order_id=?", (sell,)).fetchone()[0] == "pending"
        assert standing.entry_refusal(c, other, OPEN + timedelta(minutes=1)) is None
        assert pa._run(c, second)["enabled"]
        c.execute("UPDATE paper_accounts SET cash='1200' WHERE id='live'")
        assert standing.entry_refusal(c, "live", OPEN + timedelta(minutes=2)) == standing.LIMIT_REASON
    next_open = datetime(2026, 12, 21, 14, 30, tzinfo=UTC)
    standing.checkpoint(temp_db, next_open)
    with paper.transaction(temp_db) as c:
        assert standing.entry_refusal(c, "live", next_open) is None
        assert "reseed" in c.execute("SELECT signal_json FROM automation_signals WHERE run=?", (first,)).fetchone()[0]
        day = standing.history(c, pa._run(c, first), next_open)["days"][1]
        assert day["final"] and day["metrics"]["net_pnl"] == -21


def test_optional_account_loss_gate_and_version_edit(temp_db, monkeypatch):
    second = workspace.create_portfolio(temp_db, PROFILE, workspace.PortfolioSettings(name="Second"))["id"]
    third = workspace.create_portfolio(temp_db, PROFILE, workspace.PortfolioSettings(name="Third"))["id"]
    runs = [start(temp_db, book) for book in ("live", second, third)]
    edit = standing_routes.SettingsEdit(account_daily_loss=.005, max_positions=2, max_position_pct=.1)
    result = standing_routes.update_settings(temp_db, runs[0], edit, OPEN - timedelta(minutes=20))
    assert result["version"] == 2
    prepare(temp_db, monkeypatch)
    with paper.transaction(temp_db) as c:
        assert all(pa._run(c, run)["enabled"] for run in runs)
        c.execute("UPDATE paper_accounts SET cash='984' WHERE id='live'")
        assert standing.entry_refusal(c, second, OPEN + timedelta(minutes=2)) == standing.ACCOUNT_REASON
        assert standing.entry_refusal(c, third, OPEN + timedelta(minutes=2)) == standing.ACCOUNT_REASON
        assert standing.portfolio_setting(c, "live", "max_positions", 5) == 2
        assert pa._position_size_refusal(c, "live", Decimal("110"), 1)
    pa.stop_automation(temp_db, runs[1])
    with paper.transaction(temp_db) as c:
        assert pa._run(c, runs[0])["enabled"] and pa._run(c, runs[2])["enabled"]


def test_paused_book_rolls_equity_without_preparing_entries(temp_db, monkeypatch):
    other = workspace.create_portfolio(temp_db, PROFILE, workspace.PortfolioSettings(name="Paused"))["id"]
    running, paused = start(temp_db), start(temp_db, other)
    edit = standing_routes.SettingsEdit(account_daily_loss=.005)
    standing_routes.update_settings(temp_db, running, edit, OPEN - timedelta(minutes=20))
    prepare(temp_db, monkeypatch)
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_accounts SET cash='900' WHERE id=?", (other,))
        c.execute("INSERT INTO paper_positions VALUES (?,'QQQ',1,'100')", (other,))
    run_pause.pause(temp_db, paused, now=OPEN + timedelta(hours=1))
    monday = OPEN + timedelta(days=3)
    trade(temp_db, "QQQ", 100, monday)
    standing.checkpoint(temp_db, monday)
    with paper.transaction(temp_db) as c:
        assert pa.paused(pa._run(c, paused))
        assert Decimal(standing._read_day(c, other, standing._day(monday))["baseline"]) == 1000
        assert not c.execute("SELECT 1 FROM standing_run_days WHERE run=? AND session=?",
                             (paused, standing._day(monday))).fetchone()
        assert standing.entry_refusal(c, other, monday) == "Standing automation is preparing the session."
        assert standing.entry_refusal(c, "live", monday) is None
    trade(temp_db, "QQQ", 88, monday + timedelta(minutes=1))
    with paper.transaction(temp_db) as c:
        assert standing.entry_refusal(c, "live", monday + timedelta(minutes=1)) == standing.ACCOUNT_REASON


def test_webull_loss_cancels_only_automated_buy(temp_db, monkeypatch):
    import hashlib

    run = start(temp_db)
    snapshot = {"value": "1000", "synced": OPEN.isoformat(), "position_details": []}
    import json
    with paper.transaction(temp_db) as c:
        c.execute("INSERT INTO sandbox_book VALUES ('live',?,?)",
                  (hashlib.sha256(b"fixture").hexdigest(), json.dumps(snapshot)))
    prepare(temp_db, monkeypatch)
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE sandbox_book SET snapshot=json_set(snapshot,'$.value','970') WHERE book='live'")
        job = uuid4().hex
        c.execute("""INSERT INTO paper_automation_jobs
            (id,run_id,book,symbol,interval,strategy,candle,cutoff,status)
            VALUES (?,?,'live','SPY','1m','sma-crossover-v1',?,?,'submitted')""",
                  (job, run, paper.stamp(OPEN), paper.stamp(OPEN)))
        c.execute("INSERT INTO tickets VALUES ('entry','live','SPY','BUY',1,'100','submitted',?,?)",
                  (paper.stamp(OPEN), job))
        assert standing.entry_refusal(c, "live", OPEN) == standing.LIMIT_REASON
    seen = []
    monkeypatch.setattr(venues, "sandbox", lambda path, params, body: seen.append(json.loads(body)["client_order_id"]))
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return OPEN
    monkeypatch.setattr(venues, "datetime", Clock)
    venues.cancel_paused_entries(temp_db, "live", "fixture", {"broker_orders": [
        {"ref": "entry", "side": "BUY", "status": "submitted"},
        {"ref": "manual", "side": "BUY", "status": "submitted"},
        {"ref": "protective", "side": "SELL", "status": "submitted"},
    ]})
    assert seen == ["entry"]


def test_switch_limits_and_durable_force_out(temp_db, monkeypatch):
    run = start(temp_db)
    prepare(temp_db, monkeypatch)
    now = OPEN + timedelta(hours=1)
    active = {"strategy": "ema_cross", "params": None}
    alternative = {"strategy": "rsi_reversion", "params": None}
    previous = {"active": [active], "status": "active", "source": "ai", "since": paper.stamp(OPEN)}
    result = {"active": [alternative], "status": "active", "symbol": "SPY", "horizon": "scalp",
              "candidates": [{"strategy": "ema_cross", "fit": .8, "scorecard": {"expectancy": 1.0}},
                             {"strategy": "rsi_reversion", "fit": .9, "scorecard": {"expectancy": 1.3}}]}
    with paper.transaction(temp_db) as c:
        assert standing.switch_policy(c, run, previous, result, now, "schedule")["active"] == [active]
        assert standing.switch_policy(c, run, previous, result, now, "volatility")["error"] == "switch:minimum active time"
        prior = dict(previous, since=paper.stamp(OPEN - timedelta(days=4)))
        assert standing.switch_policy(c, run, prior, result, now, "news")["active"] == [alternative]
        weak = dict(result, candidates=[result["candidates"][0],
                                        dict(result["candidates"][1], scorecard={"expectancy": 1.04})])
        assert standing.switch_policy(c, run, prior, weak, now, "news")["error"] == "switch:challenger margin"
        for index in (1, 2):
            standing.record_exit(c, {"entry_price": "100", "quantity": 1, "instrument": "stock",
                                     "exit_order": index, "exit_plan": '{"stop_loss":98}', "run": run,
                                     "entry_strategy": "ema_cross", "exit_reason": "stop_loss"}, 98, 1, now)
        assert standing.forced_strategies(c, run, now) == {"ema_cross"}
        forced = standing.switch_policy(c, run, previous, result, now, "schedule")
        assert forced["active"] == [] and forced["error"] == "switch:forced_out"


def test_preopen_is_idempotent_and_allows_first_open_after_downtime(temp_db, monkeypatch):
    run = start(temp_db)
    moment = OPEN - timedelta(minutes=15)
    prepare(temp_db, monkeypatch, moment)
    standing.checkpoint(temp_db, moment + timedelta(minutes=5))
    with paper.transaction(temp_db) as c:
        days = c.execute("SELECT prepared_at FROM standing_run_days WHERE run=?", (run,)).fetchall()
        assert [row[0] for row in days] == [paper.stamp(moment)]
        assert standing.entry_refusal(c, "live", moment) == "Standing automation is waiting for the regular session."
        assert standing.entry_refusal(c, "live", OPEN) is None


from backend.tests.test_auth_accounts import account_db, http  # noqa: E402,F401


@pytest.mark.thread
def test_templates_settings_and_pause_all_enforce_account_guards(http, account_db):
    path, client = account_db, http
    details = {"display_name": "Standing owner", "login": "standing-owner", "password": "Rudder!Lake7"}
    owner = client.post("/api/auth/sign-up", json=details).json()["account"]["id"]
    with paper.transaction(path) as c:
        book = c.execute("SELECT id FROM paper_portfolios WHERE profile_id=?", (owner,)).fetchone()[0]
    second = workspace.create_portfolio(path, owner, workspace.PortfolioSettings(name="Second"))["id"]
    run = start(path, book)
    templates = f"/api/profiles/{owner}/automation/templates"
    settings = f"/api/paper/automation/{run}/settings"
    client.post("/api/auth/sign-out")
    assert client.post(templates, json={"name": "Sample", "run": run}).status_code == 401
    assert client.put(settings, json={"daily_loss": .015}).status_code == 401
    client.post("/api/auth/sign-in", json={"login": details["login"], "password": details["password"]})
    first = client.put(settings, json={"daily_loss": .015, "expected_version": 1})
    assert first.status_code == 200 and first.json()["version"] == 2
    assert client.put(settings, json={"daily_loss": .012, "expected_version": 1}).status_code == 409
    saved = client.post(templates, json={"name": "Sample", "run": run})
    assert saved.status_code == 201
    target = templates + "/" + saved.json()["id"]
    assert client.put(target, json={"name": "Renamed"}).status_code == 200
    resumed = client.post(target + "/start", json={"book": second, "webull_paper": False})
    assert resumed.status_code == 201, resumed.text
    second_run = resumed.json()["run"]["id"]
    assert client.post(target + "/start", json={"book": second, "webull_paper": False}).status_code == 409
    assert client.delete(target).status_code == 204
    result = client.post(f"/api/profiles/{owner}/automation/pause-all").json()["runs"]
    assert {item["run"] for item in result if item["paused"]} == {run, second_run}
