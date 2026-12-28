"""Live automation (Prompt 87 F): runs, arming, the engine and the life of a lot. Schwab is mocked at the HTTP boundary, prices are
rows of a temp database, and the locks are opened in this process only."""
import ast
import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

import httpx2 as httpx
import pytest

from backend import exits, live_automation as auto, live_execution as live, main, replay_soak, schwab, settings
from backend.brokers import schwab_orders, webull_orders
from backend.observations import record_observation
from backend.timeframes import EASTERN, session_bounds
from backend.tests.fake_schwab import ACCOUNT, CALL, order, stock
from backend.tests.test_live_execution import LIMITS, Http, activate, broker, clock, db, linked, rows  # noqa: F401

SPY = [dict(symbol="SPY", interval="15m")]
PROFILE = exits.ExitProfile("intraday", stop_atr=1.5, trail_atr=2.0, signal_reversal=True, event_exit="flatten").to_dict()
QUARTER = 900


def found(**changes):
    return {**dict(qualified=True, reason=None, evidence_id="7:2026-12-22", strategy="ema", label="EMA crossover", params={"short": 9, "long": 21},
                   entry_rule="state", exit_profile=PROFILE, interval="15m", horizon="intraday", side="long", numbers=dict(trades=60)), **changes}


class Desk:
    """The owner's page, the engine, Schwab and the tape."""

    def __init__(self, http, broker, clock):
        self.http, self.broker, self.clock, self.db = http, broker, clock, http.db
        self.engine, self.last = auto.Engine(self.db), 600.0
        broker.place = self.market
        self.history()

    # ----- prices

    def jump(self, *moment):
        self.clock.set(datetime(2026, 12, *moment, tzinfo=UTC))
        self.history()
        live.take_lease(self.db)

    def history(self):
        """Three sessions of rising minutes, up to the clock."""
        change(self, "DELETE FROM webull_bars")
        now, minutes = self.clock.now(), []
        for back in range(8, -1, -1):
            if bounds := session_bounds(now.astimezone(EASTERN).date() - timedelta(days=back)):
                at = bounds[0]
                while at < min(bounds[1], now - timedelta(minutes=1)):
                    minutes.append(at)
                    at += timedelta(minutes=1)
        self.bars({at: 600 - (len(minutes) - 1 - index) * 0.02 for index, at in enumerate(minutes)})

    def bars(self, prices):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany("INSERT INTO webull_bars VALUES ('SPY',?,'RTH',?,'t',?,?,?,?,1000)", [
                (f"{at:%Y-%m-%dT%H:%M:%SZ}", (at + timedelta(minutes=1)).isoformat(timespec="microseconds"), price, price + 0.5, price - 0.5, price)
                for at, price in prices.items()])

    def trade(self, price, ago=0.1):
        """A print, with Schwab's quote around it."""
        self.last, now = price, self.clock.now()
        self.broker.quotes["SPY"] = dict(bidPrice=price, askPrice=round(price + 0.02, 2))
        record_observation(self.db, {"id": "SPY", "time": int((now - timedelta(seconds=ago)).timestamp() * 1000), "price": price}, now)

    def candle(self, price=None):
        """The next quarter hour passes at this price."""
        price, start = price or self.last, self.clock.now()
        self.clock.advance(QUARTER)
        self.bars({(start + timedelta(minutes=minute)).replace(second=0, microsecond=0): price for minute in range(15)})
        self.trade(price)

    def rise(self, price=620):
        """A completed minute at this price, which the trail follows."""
        self.trade(price)
        self.step(60)

    def seed(self):
        """The first candle of a run only records the states."""
        self.candle()
        self.step()

    # ----- Schwab

    def hold(self, quantity, average=600.02, symbol="SPY"):
        others = [row for row in self.broker.positions if row["instrument"]["symbol"] != symbol]
        self.broker.positions = others + ([dict(stock(symbol, quantity, quantity * self.last), averagePrice=average)] if quantity else [])

    def held(self):
        return next((row["longQuantity"] for row in self.broker.positions if row["instrument"]["symbol"] == "SPY"), 0)

    def market(self, body):
        """Marketable orders fill at once, stops rest."""
        leg = body["orderLegCollection"][0]
        if body["orderType"] == "STOP":
            return self.broker.accept(body)
        sign, price = (1, 600.02) if leg["instruction"] == "BUY" else (-1, self.last)
        if leg["instrument"]["symbol"] == "SPY":
            self.hold(self.held() + sign * leg["quantity"])
        return self.broker.accept(body, **self.broker.fill(leg["quantity"], price, self.clock.text()))

    def refuse(self, kind):
        """Schwab says no to this order type and takes the others."""
        self.broker.place = lambda body: httpx.Response(400, json={}) if body["orderType"] == kind else self.market(body)

    def fills(self, order, quantity=None, price=600.02):
        """A resting order fills."""
        whole = order["orderLegCollection"][0]
        done = whole["quantity"] if quantity is None else quantity
        order.update(self.broker.fill(done, price, self.clock.text()))
        if done < whole["quantity"]:
            order.update(status="WORKING", remainingQuantity=whole["quantity"] - done)
        self.hold(self.held() + (done if whole["instruction"] == "BUY" else -done))

    def listed(self, kind):
        return [row for row in self.broker.orders if row["orderType"] == kind]

    def account(self):
        with auto._reading(self.db) as db:
            return live.run_account(db, dict(profile=self.http.owner, account=self.http.account))

    # ----- the engine and the page

    def step(self, seconds=0, passes=1):
        for _ in range(passes):
            self.clock.advance(seconds)
            asyncio.run(self.engine.step())

    def create(self, **changes):
        self.run = self.http.ok("post", "/automation/runs", 201, **{**dict(account=self.http.account, tickers=SPY), **changes})["id"]
        return self

    def arm(self, status=200, **changes):
        view = self.view()
        return self.http.ok("post", f"/automation/runs/{self.run}/arm", status,
                            **{**dict(settings_hash=view["settings_hash"], typed=view["arm_text"]), **changes})

    def view(self):
        return next(run for run in self.http.ok("get", "/automation")["runs"] if run["id"] == self.run)

    def jobs(self):
        return rows(self.db, "SELECT outcome, reason FROM live_automation_jobs ORDER BY id")

    def lot(self, *names):
        """The newest lot: one value, or several."""
        row = rows(self.db, f"SELECT {', '.join(names)} FROM live_automation_lots ORDER BY rowid DESC LIMIT 1")
        return row and (row[0] if len(names) > 1 else row[0][0])

    def alerts(self):
        return " ".join(alert["text"] for alert in self.view()["alerts"])

    def armed(self):
        """An armed run whose signal is seeded: the next candle buys."""
        self.create()
        self.arm()
        self.seed()
        return self

    def bought(self):
        """A lot of 8 SPY with its stop resting at Schwab."""
        self.armed().candle()
        self.step()
        self.step(1, 2)
        assert (self.lot("state"), [row["status"] for row in self.listed("STOP")]) == ("open", ["WORKING"]), self.jobs()
        self.step(6)
        return self


@pytest.fixture
def evidence(monkeypatch):
    """What qualifies, by ticker."""
    known = {"SPY": found()}
    monkeypatch.setattr(auto, "qualified", lambda db, symbol, horizon, interval, now: known.get(symbol) or dict(
        qualified=False, reason=f"{symbol} has no {horizon} {interval} test result. Run a refresh.", reasons=[]))
    return known


@pytest.fixture
def locked(linked, broker, clock, evidence, monkeypatch):
    """A desk as it is today: the account is activated, and the locks in the code and in .env are closed."""
    monkeypatch.setattr(auto, "_now", clock.now)
    monkeypatch.setattr(auto, "monotonic", clock.elapsed)
    monkeypatch.setattr(live, "HOLDER", "this process")
    schwab.get_client().limiter = schwab.RateLimiter(limit=10**6)       # it runs on the real clock
    activate(linked)
    return Desk(linked, broker, clock)


def set_env(**values):
    names = dict(BULLWARD_LIVE_EXECUTION=1, BULLWARD_LIVE_AUTOMATION=1) | values
    settings.ENV_FILE.write_text("".join(f"{name}={value}\n" for name, value in names.items()), encoding="utf-8")


@pytest.fixture
def desk(locked, monkeypatch):
    """Every lock is open, in this process and an isolated .env only."""
    monkeypatch.setattr(live, "LIVE_EXECUTION_ACTIVATION_ALLOWED", True)
    monkeypatch.setattr(live, "LIVE_AUTOMATION_ACTIVATION_ALLOWED", True)
    set_env()
    asyncio.run(asyncio.to_thread(live.take_lease, locked.db))
    return locked


# ------------------------------------------------------------------------------- observing

def no_transport(patch):
    """Nothing may even ask for a way to write."""
    patch.setattr(live, "_transport", lambda account: pytest.fail("the write transport"))


def test_an_observing_run_records_what_it_would_buy_and_never_writes(locked, monkeypatch):
    """As the app is today: every lock closed, and the account's real facts."""
    no_transport(monkeypatch)
    locked.create().seed()
    assert locked.jobs()[0][0] == "none" and "Re-seeded" in locked.jobs()[0][1]
    locked.candle()
    locked.step()
    outcome, reason = locked.jobs()[-1]
    assert outcome == "would_order" and reason.startswith("Would buy 8 SPY at 600.32 with a stop at 59")
    assert locked.broker.writes == [] and rows(locked.db, "SELECT count(*) FROM live_order_intents") == [(0,)]
    planned, risk, facts = rows(locked.db, "SELECT planned, planned_risk, facts FROM live_automation_jobs ORDER BY id DESC")[0]
    planned = json.loads(planned)
    assert float(risk) == pytest.approx((600.32 - float(planned["stop"])) * 8)
    assert "100000" not in json.dumps([planned, facts]) and "50000" not in json.dumps([planned, facts])      # no balance is stored
    view = locked.view()
    assert view["sentence"] == "Observing. Sends no orders." and len(view["today"]["would_order"]) == 1
    assert {lock["id"] for lock in view["locks"] if not lock["open"]} == {"code", "setting", "automation_code", "automation_setting", "arming"}
    assert all(lock["opens"] for lock in view["locks"] if not lock["open"])


def test_an_observing_run_never_writes_with_every_lock_open(desk, monkeypatch):
    no_transport(monkeypatch)
    desk.create().seed()
    desk.candle()
    desk.step(passes=3)
    assert desk.jobs()[-1][0] == "would_order" and rows(desk.db, "SELECT count(*) FROM live_order_intents") == [(0,)]


def test_an_observing_run_shows_the_gates_that_refuse(locked):
    locked.create().seed()
    locked.broker.initial["liquidationValue"] = 103000.0            # down 3% today, and the account's limit is 2%
    locked.candle()
    locked.step()
    assert locked.jobs()[-1][0] == "refused" and "loss has reached the limit" in locked.jobs()[-1][1]


def test_without_evidence_a_run_buys_nothing_and_says_why(desk, evidence):
    evidence.clear()
    desk.armed().candle()
    desk.step()
    assert desk.jobs() == [("none", "SPY has no intraday 15m test result. Run a refresh.")] * 2 and desk.broker.placed() == []
    assert desk.view()["tickers"][0] | {"last": 0} == dict(SPY[0], qualifies=False, strategy=None, evidence_id=None, numbers=None, last=0,
                                                           reason="SPY has no intraday 15m test result. Run a refresh.")


def test_a_candle_is_decided_once_and_a_missed_one_reseeds(locked):
    locked.create().seed()
    locked.step(passes=2)
    assert len(locked.jobs()) == 1
    locked.candle()
    locked.candle()         # the engine slept through one
    locked.step()
    assert len(locked.jobs()) == 2 and "Re-seeded" in locked.jobs()[-1][1]
    locked.candle()
    locked.clock.advance(91)            # too late for this one, and it is never replayed
    locked.step()
    assert len(locked.jobs()) == 2


def test_a_candle_without_prices_is_a_refusal(locked):
    locked.create()
    locked.clock.advance(QUARTER + 5)
    locked.step()
    assert locked.jobs() == []
    locked.step(60)
    assert locked.jobs() == [("refused", "No completed bar arrived for this candle.")]


def test_no_run_costs_one_read_and_no_lease(locked, monkeypatch):
    monkeypatch.setattr(auto, "transaction", lambda path: pytest.fail("a write"))
    locked.step()
    assert rows(locked.db, "SELECT * FROM live_automation_lease") == [] and auto.symbols(locked.db) == set()


def test_the_backend_feeds_the_tickers_of_a_run_and_of_its_lot(desk):
    desk.bought()
    assert auto.symbols(desk.db) == {"SPY"}
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
    assert auto.symbols(desk.db) == {"SPY"}
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop", lot="hand_over")
    assert auto.symbols(desk.db) == set()
    assert auto.symbols(desk.db.parent / "missing.sqlite3") == set()        # paper's feeds share the caller


# ------------------------------------------------------------------------------- settings and controls

@pytest.mark.parametrize("changes, words", [
    (dict(risk_pct="1.01"), "The risk per trade can be at most 1%"), (dict(loss_pct="2.5"), "loss limit per session can be at most 2%"),
    (dict(position_pct="41"), "size of a position can be at most 40%"), (dict(tickers=SPY * 2), "each ticker once")])
def test_settings_stay_within_the_caps_of_the_account(locked, changes, words):
    for path in ("/automation/preview", "/automation/runs"):
        assert words in locked.http.refused("post", path, 422, **{**dict(account=locked.http.account, tickers=SPY), **changes})


@pytest.mark.parametrize("bad", [dict(tickers=[]), dict(tickers=[dict(symbol=s) for s in ("A", "B", "C", "D", "E", "F")]), dict(max_entries=11),
                                 dict(tickers=[dict(symbol="SPY", interval="1d")]), dict(tickers=[dict(symbol="BRK.B")]), dict(paper_run="x"),
                                 dict(mode="armed"), dict(risk_pct="0")])
def test_a_setup_outside_the_scope_is_refused(locked, bad):
    locked.http.refused("post", "/automation/runs", 422, **{**dict(account=locked.http.account, tickers=SPY), **bad})


def test_a_new_run_observes_with_the_defaults_and_an_account_has_one(locked):
    locked.create()
    view = locked.view()
    assert view["settings"] == dict(tickers=SPY, risk_pct="0.25", position_pct="10", loss_pct="1", max_entries=3, max_losing=3)
    assert view["state"] == "running" and view["armed"] is False
    assert "a live run already" in locked.http.refused("post", "/automation/runs", 409, account=locked.http.account, tickers=SPY)
    page = locked.http.ok("get", "/automation")
    assert page["accounts"][0]["run"] == view["id"] and page["session"]["trading_now"]
    preview = locked.http.ok("post", "/automation/preview", account=locked.http.account, tickers=[*SPY, dict(symbol="QQQ")])
    assert [row["qualifies"] for row in preview["tickers"]] == [True, False]


def test_another_profile_sees_and_changes_nothing(desk):
    desk.bought()
    other = Http(desk.db, "other@example.test")
    assert other.ok("get", "/automation")["runs"] == [] and other.ok("post", "/automation/off")["runs"] == []
    for method, path, body in (("put", "", dict(tickers=SPY, settings_hash="a" * 64)), ("post", "/pause", {}), ("post", "/resume", {}), ("post", "/stop", {}),
                               ("post", "/disarm", {}), ("post", "/arm", dict(settings_hash="a" * 64)), ("get", "/jobs", {})):
        other.refused(method, f"/automation/runs/{desk.run}{path}", 404, **body)
    other.refused("post", f"/automation/lots/{desk.lot('id')}/settle", 404, typed="hand over spy")
    other.refused("post", "/automation/runs", 404, account=desk.http.account, tickers=SPY)
    assert desk.view()["armed"] and desk.lot("state") == "open"


def test_pause_and_stop_end_the_buying_and_keep_the_lot(desk):
    desk.bought()
    desk.http.ok("post", f"/automation/runs/{desk.run}/pause")
    assert desk.view()["sentence"] == "No new buys. Still manages 8 SPY and can sell it."
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
    desk.http.refused("post", f"/automation/runs/{desk.run}/resume", 409)
    desk.clock.advance(60)
    desk.trade(580)
    desk.fills(desk.listed("STOP")[0], price=580)
    desk.step(6)
    assert desk.lot("state", "exit_reason", "realized") == ("closed", "stop_loss", "-160.16")
    desk.create()


def test_all_off_pauses_every_run_and_leaves_manual_trading_alone(desk):
    desk.bought()
    assert desk.http.ok("post", "/automation/off")["runs"][0]["state"] == "paused"
    assert not desk.view()["armed"] and desk.listed("STOP")[0]["status"] == "WORKING"
    assert desk.http.prepare(dict(side="sell", instrument="AAPL", quantity=1, limit_price="191"))["can_confirm"]


def test_decisions_come_in_pages(locked, monkeypatch):
    monkeypatch.setattr(auto, "JOBS_PAGE", 2)
    locked.create().seed()
    for _ in range(2):
        locked.candle()
        locked.step()
    first = locked.http.ok("get", f"/automation/runs/{locked.run}/jobs")
    second = locked.http.ok("get", f"/automation/runs/{locked.run}/jobs?cursor={first['next']}")
    assert [len(first["jobs"]), len(second["jobs"]), second["next"]] == [2, 1, None] and first["jobs"][0]["order"]["quantity"] == 8


# ------------------------------------------------------------------------------- arming

def test_arming_needs_the_words_the_settings_and_a_session(desk):
    desk.create()
    assert desk.view()["arm_text"] == "ARM AUTOMATION 4321"
    desk.arm(422, typed="yes")
    desk.arm(409, settings_hash="0" * 64)
    armed = desk.arm(typed=" arm  automation 4321 ")
    assert armed["armed"] and armed["sentence"] == "Armed until 4:00 PM ET. Sends orders."
    assert desk.arm()["armed_until"] == armed["armed_until"] and desk.arm()["events"] == armed["events"]
    assert not desk.http.ok("post", f"/automation/runs/{desk.run}/disarm")["armed"]
    desk.step(5.6 * 3600)           # 15:36
    assert "No buys are left" in desk.arm(409)["detail"]


def test_arming_needs_a_sign_in_that_lasts(desk):
    desk.create()
    client = schwab.get_client()
    client._save({**client._load(), "refresh_expires_at": (desk.clock.now() + timedelta(hours=6)).timestamp()})
    assert "sign-in ends too close" in desk.arm(409)["detail"] and "sign-in ends before the end of the session" in desk.alerts()
    client._save({**client._load(), "refresh_expires_at": (desk.clock.now() + timedelta(hours=7)).timestamp()})
    assert desk.arm()["armed"] and "before the end of the next session" in desk.alerts()


CLOSED = dict(
    code=lambda desk, patch: patch.setattr(live, "LIVE_EXECUTION_ACTIVATION_ALLOWED", False),
    automation_code=lambda desk, patch: patch.setattr(live, "LIVE_AUTOMATION_ACTIVATION_ALLOWED", False),
    setting=lambda desk, patch: set_env(BULLWARD_LIVE_EXECUTION=0),
    automation_setting=lambda desk, patch: set_env(BULLWARD_LIVE_AUTOMATION=0),
    account=lambda desk, patch: desk.http.ok("post", "/accounts/{a}/execution/deactivate"),
    kill=lambda desk, patch: patch.setenv("BULLWARD_LIVE_KILL_SWITCH", "1"),
    rearm=lambda desk, patch: change(desk, "UPDATE live_execution_state SET rearm_needed=1 WHERE scope<>'global'"),
    recovery=lambda desk, patch: patch.setattr(live, "_ready", set()),
    lease=lambda desk, patch: change(desk, "UPDATE live_automation_lease SET holder='another backend', heartbeat=?",
                                     (desk.clock.now() + timedelta(seconds=QUARTER)).isoformat()),
    run=lambda desk, patch: desk.http.ok("post", f"/automation/runs/{desk.run}/pause"))


def change(desk, sql, *args):
    with closing(sqlite3.connect(desk.db)) as connection, connection:
        connection.execute(sql, args)


@pytest.mark.parametrize("lock", CLOSED)
def test_each_closed_lock_alone_refuses_the_arming_and_the_buy(desk, monkeypatch, lock):
    desk.create()
    with monkeypatch.context() as patch:
        CLOSED[lock](desk, patch)
        assert lock in {row["id"] for row in desk.arm(423)["detail"]["locks"]}
    desk.http.ok("post", f"/automation/runs/{desk.run}/resume")
    set_env()
    change(desk, "UPDATE live_automation_lease SET holder='this process', heartbeat=?", desk.clock.now().isoformat())
    change(desk, "UPDATE live_execution_state SET rearm_needed=0 WHERE scope<>'global'")
    if lock == "account":
        activate(desk.http)
    desk.arm()
    desk.seed()
    CLOSED[lock](desk, monkeypatch)
    desk.candle()
    desk.step()
    assert desk.broker.placed() == [] and desk.lot("id") == [], desk.jobs()


COVERED = dict(
    settings=lambda desk, evidence: desk.http.ok("put", f"/automation/runs/{desk.run}", tickers=SPY, max_entries=2,
                                                 settings_hash=desk.view()["settings_hash"]),
    limits=lambda desk, evidence: desk.http.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "max_open_orders": 9}),
    connection=lambda desk, evidence: change(desk, "UPDATE broker_bindings SET connected_at='2026-12-23T15:00:01+00:00'"),
    activation=lambda desk, evidence: change(desk, "UPDATE live_execution_state SET activated_at='x' WHERE scope<>'global'"),
    epoch=lambda desk, evidence: change(desk, "UPDATE live_execution_state SET epoch=epoch+1 WHERE scope<>'global'"),
    evidence=lambda desk, evidence: evidence.update(SPY=found(evidence_id="8:2026-12-23")),
    params=lambda desk, evidence: evidence.update(SPY=found(params={"short": 8, "long": 21})),
    exit_profile=lambda desk, evidence: evidence.update(SPY=found(exit_profile={**PROFILE, "stop_atr": 1.4})),
    no_evidence=lambda desk, evidence: evidence.clear(),
    session=lambda desk, evidence: desk.clock.advance(6 * 3600))


@pytest.mark.parametrize("item", COVERED)
def test_each_thing_an_arming_stands_on_ends_it_alone(desk, evidence, item):
    desk.armed()
    COVERED[item](desk, evidence)
    assert not desk.view()["armed"]
    with closing(sqlite3.connect(desk.db)) as connection:
        connection.row_factory = sqlite3.Row
        run = connection.execute("SELECT * FROM live_automation_runs").fetchone()
        assert run["mode"] == "observe" or live.arming_problem(connection, live.run_account(connection, run), run,
                                                               auto.evidence_of(connection, run, desk.clock.now()))


def test_an_ended_arming_observes_from_the_next_candle(desk):
    desk.armed()
    change(desk, "UPDATE live_execution_state SET epoch=epoch+1 WHERE scope<>'global'")
    desk.candle()
    desk.step()
    assert desk.jobs()[-1][0] == "would_order" and desk.broker.placed() == []
    assert "Arm the run again" in desk.view()["events"][0]["cause"]


@pytest.mark.parametrize("ends", ["kill", "deactivate", "activate", "restart"])
def test_what_the_owner_does_ends_an_arming_through_the_epoch(desk, ends):
    desk.armed()
    if ends == "kill":
        desk.http.ok("post", "/execution/kill")
        desk.http.ok("post", "/execution/rearm", typed="re-arm")
    elif ends == "restart":
        live.recover(desk.db)
    elif ends == "deactivate":
        desk.http.ok("post", "/accounts/{a}/execution/deactivate")
    if ends in ("deactivate", "activate"):
        desk.http.ok("post", "/accounts/{a}/execution/activate", typed="activate live trading 4321")
    desk.http.ok("post", "/accounts/{a}/execution/rearm", typed="re-arm")
    assert [lock["id"] for lock in desk.view()["locks"] if not lock["open"]] == ["arming"]


def test_an_activation_ends_an_arming_by_its_epoch_alone(desk):
    desk.armed()
    before = rows(desk.db, "SELECT activated_at FROM live_execution_state WHERE scope<>'global'")[0][0]
    desk.http.ok("post", "/accounts/{a}/execution/activate", typed="activate live trading 4321")
    desk.http.ok("post", "/accounts/{a}/execution/rearm", typed="re-arm")
    change(desk, "UPDATE live_execution_state SET activated_at=? WHERE scope<>'global'", before)
    assert not desk.view()["armed"]


def test_a_kill_switch_in_a_setting_ends_the_arming_for_good(desk, monkeypatch):
    """F6: when the setting goes, nothing buys again by itself."""
    desk.armed()
    with monkeypatch.context() as patch:
        patch.setenv("BULLWARD_LIVE_KILL_SWITCH", "1")
        desk.step()
    assert not desk.view()["armed"] and "BULLWARD_LIVE_KILL_SWITCH is set." in str(desk.view()["events"][0])
    desk.candle()
    desk.step()
    assert desk.jobs()[-1][0] == "would_order" and desk.broker.placed() == []


def test_settings_are_saved_over_the_ones_the_form_showed(desk):
    desk.create()
    seen, path = desk.view()["settings_hash"], f"/automation/runs/{desk.run}"
    desk.http.ok("put", path, tickers=SPY, max_entries=2, settings_hash=seen)
    assert "changed in the meantime" in desk.http.refused("put", path, 409, tickers=SPY, max_entries=4, settings_hash=seen)
    assert desk.view()["settings"]["max_entries"] == 2
    desk.http.refused("put", path, 422, tickers=SPY)


def test_old_decisions_go_at_the_first_pass_of_a_day(desk):
    desk.armed()
    old = lambda: change(desk, "INSERT INTO live_automation_jobs (run, symbol, interval, candle, ended_at, mode, reason, created_at) "
                 "VALUES (?, 'SPY', '15m', 'old', 'x', 'observe', 'x', '2026-09-20')", desk.run)
    old()
    desk.step()
    assert len(desk.jobs()) == 2
    desk.clock.advance(86400)
    desk.step()
    assert len(desk.jobs()) == 1
    old()
    change(desk, "UPDATE live_automation_jobs SET outcome='ordered', planned='{}', planned_risk='1' WHERE candle='old'")
    desk.clock.advance(86400)
    desk.step()
    assert ("ordered", "x") in desk.jobs()


# ------------------------------------------------------------------------------- the buy

def test_an_armed_run_buys_once_with_a_day_limit_and_protects_the_lot(desk):
    desk.bought()
    buy, stop = desk.broker.placed()
    assert (buy["orderType"], buy["price"], buy["duration"], buy["orderLegCollection"][0]["quantity"]) == ("LIMIT", "600.32", "DAY", 8)
    assert (stop["orderType"], stop["duration"], stop["orderLegCollection"][0]) == (
        "STOP", "GOOD_TILL_CANCEL", dict(stop["orderLegCollection"][0], instruction="SELL", quantity=8))
    planned = json.loads(rows(desk.db, "SELECT planned FROM live_automation_jobs WHERE outcome='ordered'")[0][0])
    assert float(stop["stopPrice"]) == pytest.approx(float(planned["stop"]) - 0.30, abs=0.011)      # as far from the fill as from the limit
    assert float(desk.lot("stop_price")) == float(stop["stopPrice"])
    view = desk.view()
    assert view["lot"]["protected"] and view["sentence"] == "Managing 8 SPY." and view["today"]["entries"] == 1
    assert [row["purpose"] for row in view["lot"]["orders"]] == ["Buy", "Stop at Schwab"] and view["alerts"] == []
    desk.candle(601)
    desk.step(passes=2)
    assert len(desk.broker.placed()) == 2


@pytest.mark.parametrize("why, words", [("holds", "already holds SPY"), ("open", "an open order in SPY"),
                                        ("contract", "an open order in SPY"), ("filled", "a fill of today"),
                                        ("unread", "could not be read"), ("early", "Buys are made from"), ("event", "An event of the calendar"),
                                        ("stale", "Quote is"), ("spread", "pread"), ("penny", "below $1")])
def test_a_signal_is_refused(desk, why, words, monkeypatch):
    if why == "early":
        desk.jump(24, 14, 32)
        desk.create(tickers=[dict(symbol="SPY", interval="1m")])
        desk.arm()
        for _ in range(2):
            desk.step()
            desk.clock.advance(60)
            desk.bars({desk.clock.now().replace(second=0, microsecond=0) - timedelta(minutes=1): 600.0})
            desk.trade(600.0)
    else:
        desk.armed().candle()
    if why == "holds":
        desk.hold(200)
    elif why == "open":
        desk.broker.rest(order("BUY", "SPY", 1, price="500.00"))
    elif why == "contract":
        option = order("BUY_TO_OPEN", CALL, 1, price="1.00")
        option["orderLegCollection"][0]["instrument"]["underlyingSymbol"] = "SPY"
        desk.broker.rest(option)
    elif why == "filled":
        desk.broker.filled(order("BUY", "SPY", 1))
    elif why == "unread":
        desk.broker.positions = None
    elif why == "event":
        now = desk.clock.now()
        monkeypatch.setattr(exits, "load_event_calendar", lambda: [dict(start=now, end=now + timedelta(hours=1), kind="scheduled", symbol="*")])
    elif why == "stale":
        desk.broker.quotes["SPY"]["quoteTime"] = desk.clock.ms(60)
    elif why == "spread":
        desk.broker.quotes["SPY"]["askPrice"] = 606.0
    elif why == "penny":
        desk.broker.quotes["SPY"] = dict(bidPrice=0.90, askPrice=0.90)
    desk.step()
    outcome, reason = desk.jobs()[-1]
    assert outcome == "refused" and words in reason and desk.broker.placed() == []


def test_the_owners_shares_are_never_bought_into_or_sold(desk):
    """B1: with 200 SPY in the account nothing starts, and a lot of 8 never lets a sell reach beyond itself."""
    desk.bought()
    desk.hold(208)
    desk.clock.advance(6)
    lot, sell = desk.lot("id"), lambda quantity, purpose="exit", **price: asyncio.run(live.submit_for_run(
        desk.db, desk.run, purpose, lot, live.ticket("sell", "SPY", quantity, *price.get("kind", ("market", None, None, "day")), "normal", None)))
    for quantity in (9, 200, 208):
        with pytest.raises(live.HTTPException, match="more than the position"):
            sell(quantity)
    desk.step()
    assert desk.lot("state") == "lost_track" and len(desk.broker.placed()) == 2


def test_a_buy_that_rests_is_cancelled_and_its_filled_part_is_protected(desk):
    desk.broker.place, desk.broker.cancel = desk.broker.accept, lambda key: httpx.Response(200)
    desk.armed().candle()
    desk.step()
    buy, = desk.listed("LIMIT")
    desk.fills(buy, 3)
    desk.step(6)
    assert desk.lot("state", "bought", "remaining") == ("opening", 3, 3) and buy["status"] == "WORKING"
    assert [row["orderLegCollection"][0]["quantity"] for row in desk.listed("STOP")] == [3]
    desk.broker.cancel = lambda key: desk.broker.order(key).update(status="CANCELED", remainingQuantity=0) or httpx.Response(200)
    desk.step(31)
    desk.step(1, 3)
    assert desk.lot("state", "bought", "remaining") == ("open", 3, 3) and buy["status"] == "CANCELED"
    assert desk.listed("STOP")[0]["orderLegCollection"][0]["quantity"] == 3


def partly(desk, quantity=3):
    """A buy of 8 that fills in part, and whose cancel Schwab accepts without an effect."""
    desk.broker.place, desk.broker.cancel = desk.broker.accept, lambda key: httpx.Response(200)
    desk.armed().candle()
    desk.step()
    buy, = desk.listed("LIMIT")
    desk.fills(buy, quantity)
    return buy


def test_a_filled_part_is_protected_although_the_rest_does_not_end(desk):
    """Late fills get their own stop while the first stop continues protecting the earlier shares."""
    buy = partly(desk)
    desk.step(31, 3)
    assert desk.lot("state", "bought") == ("opening", 3) and desk.view()["lot"]["protected"]
    assert [row["orderLegCollection"][0]["quantity"] for row in desk.listed("STOP")] == [3]
    assert sum(method == "DELETE" for method, _, _ in desk.broker.writes) >= 2         # it goes on asking
    buy.update(filledQuantity=0)
    desk.fills(buy, 8)
    desk.hold(8)
    desk.broker.cancel = desk.broker.cancelled
    desk.trade(600.0)
    desk.step(6)
    assert desk.lot("bought", "remaining") == (8, 8)
    desk.trade(600.0)
    desk.step(1, 3)
    assert stops(desk) == [("WORKING", 3), ("WORKING", 5)]
    assert desk.lot("state") == "open" and desk.view()["lot"]["protected"]


def test_a_position_is_not_over_while_its_buy_can_still_fill(desk):
    buy = partly(desk)
    desk.step(31, 3)
    desk.fills(desk.listed("STOP")[0], price=598.0)
    desk.step(6)
    assert desk.lot("state", "remaining") == ("opening", 0)
    assert "entry order for SPY still needs a final answer" in desk.alerts()
    buy.update(status="CANCELED", remainingQuantity=0)
    desk.step(6)
    assert desk.lot("state", "bought", "realized") == ("closed", 3, "-6.06")


def test_a_filled_part_that_nobody_looks_after_is_an_alert(desk):
    partly(desk)
    desk.http.orders()          # the page's own read records the fill, and the engine stands still
    desk.clock.advance(125)
    assert "Not protected at Schwab: the buy of 8 SPY has not ended" in desk.alerts()


def test_the_rest_of_an_adopted_buy_is_cancelled(desk):
    """F1: the answer was lost, 3 shares appear, and the order itself is listed later."""
    def lost(body):
        if body["orderType"] == "STOP":
            return desk.market(body)
        desk.broker.rest(body, filledQuantity=3, remainingQuantity=5)
        desk.hold(3)
        hidden.append(desk.broker.orders.pop())
        return httpx.ReadTimeout("x")
    hidden, desk.broker.place = [], lost
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6)
    assert desk.lot("state", "bought") == ("open", 3)
    desk.broker.orders += hidden
    desk.step(6)
    desk.step(20)
    assert hidden[0]["status"] == "CANCELED" and desk.lot("state") == "open"


def test_a_buy_that_never_fills_ends_without_a_cooldown(desk):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    desk.step(21)
    desk.step(1)
    assert desk.lot("state", "exit_reason", "realized") == ("closed", "not_filled", None)
    desk.candle()
    desk.step()
    assert len(desk.listed("LIMIT")) == 2


def test_the_limits_of_a_run_stop_its_buys(desk):
    desk.create(max_entries=1)
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step()
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    desk.hold(0)
    desk.arm()
    for _ in range(2):
        desk.candle()
        desk.step()
    assert desk.jobs()[-1] == ("refused", "The run has used its 1 buys for today.")


def submit(desk, purpose, order, *, lot=None, job=None):
    return asyncio.run(live.submit_for_run(desk.db, desk.run, purpose, lot, order, job, evidence=auto.evidence_of))


@pytest.mark.parametrize("changes, words", [
    (dict(quantity=9), "risks more than was planned"), (dict(limit_price="601.00"), "risks more than was planned"),
    (dict(instrument="QQQ"), "does not belong to the run"), (dict(time_in_force="gtc"), "day limit orders only"),
    (dict(late=91), "too old"), (dict(quantity=17, stop="600.31"), "limit per position"), (dict(again=True), "has its order already"),
    (dict(job=99), "does not belong to the run"), ({}, None)])
def test_the_gateway_checks_a_buy_against_its_decision_itself(desk, changes, words):
    """Whatever the engine would send: one order for one young decision, within the risk that was planned for it."""
    desk.create().seed()
    desk.candle()
    desk.step()
    desk.arm()
    (job, planned), = rows(desk.db, "SELECT id, planned FROM live_automation_jobs WHERE outcome='would_order'")
    if "stop" in changes:       # so close that the risk stays within the plan
        change(desk, "UPDATE live_automation_jobs SET planned=json_set(planned, '$.stop', ?) WHERE id=?", changes["stop"], job)
    order = {**live.ticket("buy", "SPY", 8, "limit", live.Decimal("600.32"), None, "day", "normal", None),
             **{name: value for name, value in changes.items() if name in ("quantity", "limit_price", "instrument", "time_in_force")}}
    if "late" in changes:
        desk.clock.advance(changes["late"])
        live.take_lease(desk.db)
    if words is None or "again" in changes:
        assert submit(desk, "entry", order, job=job)["state"] == "accepted"
    if words is not None:
        with pytest.raises(live.HTTPException, match=words):
            submit(desk, "entry", order, job=changes.get("job", job))
        assert len(desk.broker.placed()) == int("again" in changes)


def decision(desk):
    """A second young decision of the run, as if its engine had made it."""
    end = desk.clock.now().isoformat()
    change(desk, """INSERT INTO live_automation_jobs (run, symbol, interval, candle, ended_at, mode, decision, strategy, params, evidence, planned,
                    planned_risk, outcome, reason, created_at) SELECT run, symbol, interval, 'another', ?, mode, decision, strategy, params,
                    evidence, planned, planned_risk, 'would_order', reason, ? FROM live_automation_jobs WHERE planned IS NOT NULL""", end, end)
    return rows(desk.db, "SELECT max(id) FROM live_automation_jobs")[0][0]


def in_flight(desk):
    sent = desk.http.prepare(dict(side="sell", instrument="AAPL", quantity=1, limit_price="191"))["intent"]
    change(desk, "UPDATE live_order_intents SET state='dispatching', dispatched_at=created_at WHERE id=?", sent)
    live._sending[sent] = 1


GATEWAY = dict(
    arming=(lambda desk, patch: desk.http.ok("post", f"/automation/runs/{desk.run}/disarm"), "Live execution is locked"),
    entries=(lambda desk, patch: change(desk, "INSERT INTO live_automation_days (run, session, entries) VALUES (?, '2026-12-23', 3)", desk.run),
             "used its entries"),
    flat=(lambda desk, patch: desk.hold(1), "already holds SPY"),
    ended=(lambda desk, patch: patch.setattr(live, "_ended_unseen", lambda *args: True), "has just ended"),
    sending=(lambda desk, patch: in_flight(desk), "is being sent"),
    risk=(lambda desk, patch: change(desk, "UPDATE live_automation_jobs SET planned=json_set(planned, '$.stop', '500.00'), planned_risk='810' "
                                           "WHERE planned IS NOT NULL"), "than the run may per trade"),
    prepared=(lambda desk, patch: desk.http.prepare(dict(side="buy", instrument="SPY", quantity=1, limit_price="600.10")), "is prepared"),
    contract=(lambda desk, patch: desk.http.prepare(dict(side="buy", instrument=CALL, quantity=1, limit_price="5.10")), "is prepared"))


@pytest.mark.parametrize("why", GATEWAY)
def test_the_gateway_refuses_a_buy_whatever_the_engine_checked(desk, monkeypatch, why):
    desk.create().seed()
    desk.candle()
    desk.step()
    desk.arm()
    job, buy = decision(desk), live.ticket("buy", "SPY", 8, "limit", live.Decimal("600.32"), None, "day", "normal", None)
    with monkeypatch.context() as patch:
        GATEWAY[why][0](desk, patch)
        with pytest.raises(live.HTTPException, match=GATEWAY[why][1]) as refused:
            submit(desk, "entry", buy, job=job)
    assert "LIMIT" not in [body["orderType"] for body in desk.broker.placed() if body["orderLegCollection"][0]["instruction"] == "BUY"]
    if why == "arming":
        assert [lock["id"] for lock in refused.value.detail["locks"]] == ["arming"]
    if why == "prepared":           # one that can no longer be confirmed is in nobody's way
        change(desk, "UPDATE live_automation_jobs SET ended_at=? WHERE id=?", (desk.clock.now() + timedelta(seconds=61)).isoformat(), job)
        desk.clock.advance(62)
        desk.trade(600.0)
        live.take_lease(desk.db)
        assert submit(desk, "entry", buy, job=job)["state"] == "accepted"


def test_the_gateway_takes_no_second_buy_and_no_sale_of_something_else(desk):
    desk.bought()
    buy = live.ticket("buy", "SPY", 8, "limit", live.Decimal("600.32"), None, "day", "normal", None)
    with pytest.raises(live.HTTPException, match="still has a position"):
        submit(desk, "entry", buy, job=decision(desk))
    with pytest.raises(live.HTTPException, match="does not sell the position"):         # the account holds 100 AAPL
        submit(desk, "exit", live.ticket("sell", "AAPL", 8, "market", None, None, "day", "normal", None), lot=desk.lot("id"))
    assert len(desk.broker.placed()) == 2


@pytest.mark.parametrize("lock", ["code", "setting", "automation_code", "automation_setting", "account", "lease"])
def test_a_stop_is_never_cancelled_while_no_sale_could_follow(desk, monkeypatch, lock):
    """F2, at the gateway: checked at the same moment as the request."""
    desk.bought()
    if lock == "account":
        change(desk, "UPDATE live_execution_state SET activated_at=NULL WHERE scope<>'global'")
    else:
        CLOSED[lock](desk, monkeypatch)
    stop = rows(desk.db, "SELECT intent FROM live_automation_orders WHERE purpose='protect'")[0][0]
    with pytest.raises(live.HTTPException):
        asyncio.run(live.cancel_for_run(desk.db, desk.run, stop))
    assert not any(method == "DELETE" for method, _, _ in desk.broker.writes)
    assert rows(desk.db, "SELECT cancel_requested_at FROM live_automation_orders WHERE intent=?", stop) == [(None,)]


def test_an_order_of_an_earlier_position_is_in_the_way_until_it_ends(desk):
    """F5: the stop of a position that was handed over still rests, and the shares were sold in the app."""
    desk.bought()
    lot, stop = desk.lot("id"), desk.listed("STOP")[0]
    desk.http.ok("post", f"/automation/lots/{lot}/settle", typed="hand over spy")
    desk.broker.filled(order("SELL", "SPY", 8, price="600.00"))
    desk.hold(0)
    desk.jump(24, 15, 0)
    desk.trade(600.0)
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step()
    assert desk.jobs()[-1] == ("refused", "The account has an open order in SPY.") and len(desk.listed("LIMIT")) == 1 + 1
    facts = asyncio.run(live.engine_read(desk.db, desk.account()))
    with auto._reading(desk.db) as db:
        since = desk.clock.now()
        assert [len(live.outside_orders(db, desk.run, facts, "SPY", since, mine)) for mine in (lot, "another")] == [0, 1]
    stop.update(status="CANCELED", remainingQuantity=0)
    desk.candle()
    desk.step()
    desk.step(1, 2)
    assert desk.lot("state") == "open" and desk.lot("id") != lot


def test_the_gateway_bounds_total_stop_quantity_and_cancels_only_the_runs_orders(desk):
    desk.bought()
    lot, stop = desk.lot("id"), live.ticket("sell", "SPY", 8, "stop", None, live.Decimal("590.00"), "gtc", "normal", None)
    with pytest.raises(live.HTTPException, match="combined sell orders would sell more than the position"):
        submit(desk, "protect", stop, lot=lot)
    with pytest.raises(live.HTTPException, match="stays until it is cancelled"):
        submit(desk, "protect", {**stop, "time_in_force": "day"}, lot=lot)
    manual = desk.http.ok("post", f"/automation/lots/{lot}/settle", typed="hand over spy") and desk.http.send(
        dict(side="sell", instrument="AAPL", quantity=1, limit_price="191"))
    with pytest.raises(live.HTTPException, match="does not belong to the run"):
        asyncio.run(live.cancel_for_run(desk.db, desk.run, manual["id"]))
    with pytest.raises(live.HTTPException, match="handed over"):
        submit(desk, "exit", live.ticket("sell", "SPY", 8, "market", None, None, "day", "normal", None), lot=lot)


# ------------------------------------------------------------------------------- exits

def closed(desk, reason, realized):
    assert desk.lot("state", "exit_reason", "remaining", "realized") == ("closed", reason, 0, realized), desk.view()["events"]
    assert desk.held() == 0


def test_a_trailing_stop_cancels_the_stop_and_sells_the_rest(desk):
    desk.bought()
    desk.rise()
    assert desk.lot("state") == "open" and desk.view()["lot"]["software_stop"] > "610"
    writes = len(desk.broker.writes)
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=3)
    assert [(method, body and body["orderType"]) for method, _, body in desk.broker.writes[writes:]] == [("DELETE", None), ("POST", "MARKET")]
    closed(desk, "trailing_stop", "39.84")
    assert rows(desk.db, "SELECT realized, losing FROM live_automation_days") == [("39.84", 0)]


def test_the_stop_at_schwab_sells_first_and_software_only_when_it_does_not(desk):
    desk.bought()
    desk.clock.advance(5)
    desk.trade(580)
    desk.step(passes=2)
    assert desk.lot("state") == "open" and desk.listed("STOP")[0]["status"] == "WORKING"
    desk.step(11)
    desk.step(1, 2)
    closed(desk, "stop_loss", "-160.16")


@pytest.mark.parametrize("sold", [8, 3])
def test_a_stop_that_fills_while_the_exit_begins_is_taken_off(desk, sold):
    """The cancel comes too late, for all of it or for a part."""
    desk.bought()
    stop, = desk.listed("STOP")

    def late(key):
        desk.fills(stop, sold, 598.0)
        stop.update(remainingQuantity=0, status="FILLED" if sold == 8 else "CANCELED")
        return httpx.Response(200 if sold < 8 else 400)
    desk.broker.cancel = late
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=2)
    desk.step(live.POSITIONS_LAG.total_seconds() + 5)
    desk.trade(605)
    desk.step(31, 3)
    sales = desk.listed("MARKET")
    assert [row["orderLegCollection"][0]["quantity"] for row in sales] == ([] if sold == 8 else [5])
    closed(desk, "trailing_stop", "-16.16" if sold == 8 else f"{3 * 598 + 5 * 605 - 8 * 600.02:.2f}")


def test_a_signal_that_turns_sells(desk, evidence):
    evidence["SPY"] = found(exit_profile={**PROFILE, "stop_atr": 12, "breakeven_after_r": None, "trail_atr": None})
    desk.bought()
    for price in (596, 593, 591, 590, 590):
        desk.candle(price)
        desk.step(passes=4)
    closed(desk, "signal_reversal", desk.lot("realized"))


@pytest.mark.parametrize("day, close", [(23, (21, 0)), (24, (18, 0))])
def test_a_lot_is_flat_fifteen_minutes_before_the_close(desk, day, close):
    """Also before an early close: Dec 24 ends at 13:00 ET."""
    if day == 24:
        desk.jump(24, 15, 0)
    desk.bought()
    end = datetime(2026, 12, day, *close, tzinfo=UTC)
    desk.clock.set(end - timedelta(minutes=15, seconds=30))
    desk.trade(600.0)
    desk.step(passes=2)
    assert desk.lot("state") == "open"
    desk.step(30, 1)
    desk.step(1, 2)
    closed(desk, "session_flatten", "-0.16")


def test_a_refused_sale_puts_the_stop_back_at_once_and_tries_again(desk):
    desk.bought()
    desk.refuse("MARKET")
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=2)         # the cancel, then the refused sale and the stop in one pass
    assert desk.lot("state") == "open" and [row["status"] for row in desk.listed("STOP")] == ["CANCELED", "WORKING"]
    assert "refused" in desk.alerts()
    desk.step(5, 2)
    assert len(desk.listed("STOP")) == 2
    desk.broker.place = desk.market
    desk.clock.advance(31)
    desk.trade(605)
    desk.step(1, 4)
    closed(desk, "trailing_stop", "39.84")


def test_a_closing_position_keeps_its_stop_when_the_locks_close(desk):
    """F2: the first cancel had no effect yet, and the owner switches automation off in .env."""
    desk.bought()
    desk.broker.cancel = lambda key: httpx.Response(200)
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=2)
    assert desk.lot("state") == "closing"
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    desk.broker.cancel = desk.broker.cancelled
    for _ in range(4):
        desk.clock.advance(31)
        desk.trade(605)
        desk.step()
    assert desk.lot("state") == "open" and [row["status"] for row in desk.listed("STOP")] == ["WORKING"]
    assert desk.view()["sentence"].endswith("Still manages 8 SPY but cannot sell it now.")
    set_env()
    desk.clock.advance(31)
    desk.trade(605)
    desk.step(1, 4)
    closed(desk, "trailing_stop", "39.84")


def test_a_sale_that_another_read_recorded_counts_in_the_next_pass(desk):
    """F10: the owner's page saw 3 of the stop filled before the engine read again."""
    desk.bought()
    desk.fills(desk.listed("STOP")[0], 3, 598.0)
    desk.http.orders()
    desk.step()
    assert desk.lot("remaining") == 5


def test_the_longest_holding_time_counts_candles_of_the_run_once(desk, evidence, monkeypatch):
    """The raw exit profile is stored: exit_step adapts it. And the evaluation knows the risk level."""
    evidence["SPY"] = found(exit_profile={**PROFILE, "stop_atr": 12, "trail_atr": None, "breakeven_after_r": None, "max_hold_bars": 2})
    levels, real = [], auto.signal_core.evaluate_strategies
    monkeypatch.setattr(auto.signal_core, "evaluate_strategies", lambda **given: levels.append(given["risk_level"]) or real(**given))
    desk.bought()
    assert json.loads(desk.lot("exit_profile"))["max_hold_bars"] == 2 and set(levels) == {"balanced"}
    for minutes in (27, 6):
        for _ in range(minutes):
            desk.trade(600.0)
            desk.clock.advance(60)
        assert desk.lot("state") == "open"
        desk.trade(600.0)
        desk.step(1, 3)
    closed(desk, "max_hold", "-0.16")


# ------------------------------------------------------------------------------- without protection

def test_a_stop_that_schwab_refuses_backs_off_escalates_and_keeps_trying(desk):
    desk.refuse("STOP")
    desk.armed().candle()
    desk.step(passes=2)
    for attempts, delay in enumerate(auto.PROTECT_RETRY_SECONDS[:2], start=1):
        desk.step(delay - 1)
        assert sum(body["orderType"] == "STOP" for body in desk.broker.placed()) == attempts
        desk.step(1)
    assert sum(body["orderType"] == "STOP" for body in desk.broker.placed()) == 3
    status = desk.view()["lot"]
    assert status["protection_retry"]["failures"] == 3 and not status["protected"]
    assert "Protection for 8 SPY failed 3 times" in desk.alerts()
    desk.step(auto.PROTECT_RETRY_SECONDS[2] - 1)
    assert sum(body["orderType"] == "STOP" for body in desk.broker.placed()) == 3
    desk.step(1)
    assert sum(body["orderType"] == "STOP" for body in desk.broker.placed()) == 4
    desk.clock.advance(1)
    desk.trade(580)
    desk.step(passes=2)
    closed(desk, "stop_loss", "-160.16")


def test_an_unknown_stop_blocks_every_sale_until_the_owner_settles_it(desk):
    desk.broker.place = lambda body: httpx.ReadTimeout("x") if body["orderType"] == "STOP" else desk.market(body)
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6)
    assert "answer to an order was lost: stop at schwab, 8 SPY" in desk.alerts()
    desk.trade(580)
    desk.step(1, 3)
    assert desk.lot("state") == "open" and desk.listed("MARKET") == []
    assert "A protective sell still needs confirmation" in desk.alerts()
    desk.clock.advance(live.POSITIONS_LAG.total_seconds() + 5)
    desk.trade(580)
    intent = rows(desk.db, "SELECT id FROM live_order_intents WHERE state='unknown'")[0][0]
    desk.http.ok("post", f"/orders/{intent}/resolve", resolution="not_placed", typed="RESOLVE SELL 8 SPY")
    desk.step(1, 3)
    closed(desk, "stop_loss", "-160.16")


def test_the_shares_of_a_lost_buy_are_adopted_and_protected(desk):
    def lost(body):
        if body["orderType"] == "STOP":
            return desk.market(body)
        desk.hold(8)
        return httpx.ReadTimeout("x")
    desk.broker.place = lost
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6)
    assert desk.lot("state", "bought") == ("open", 8) and len(desk.listed("STOP")) == 1
    assert "unknown outcome" in next(lock["detail"] for lock in desk.view()["locks"] if lock["id"] == "run")


def test_shares_of_a_lost_buy_are_not_adopted_next_to_another_order(desk):
    def lost(body):
        desk.hold(8)
        desk.broker.filled(order("BUY", "SPY", 8, price="601.00"))
        return httpx.ReadTimeout("x")
    desk.broker.place = lost
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6, 2)
    assert desk.lot("state", "bought") == ("opening", 0) and len(desk.broker.placed()) == 1
    desk.step(120)
    assert "Not protected at Schwab: the buy of 8 SPY has not ended clearly" in desk.alerts()


# ------------------------------------------------------------------------------- the owner and the market

OUTSIDE = dict(
    sale=(lambda desk: (desk.broker.filled(order("SELL", "SPY", 3)), desk.hold(5)), "did not place"),
    buy=(lambda desk: (desk.broker.filled(order("BUY", "SPY", 3)), desk.hold(11)), "did not place"),
    order=(lambda desk: desk.broker.rest(order("SELL", "SPY", 8, "STOP", None, "570.00")), "did not place"),
    cancel=(lambda desk: desk.listed("STOP")[0].update(status="CANCELED"), "cancelled or replaced"),
    replace=(lambda desk: desk.listed("STOP")[0].update(status="REPLACED"), "cancelled or replaced"))


@pytest.mark.parametrize("act", OUTSIDE)
def test_what_automation_did_not_do_ends_its_management(desk, act):
    desk.bought()
    OUTSIDE[act][0](desk)
    desk.step(6)
    assert desk.lot("state") == "lost_track" and OUTSIDE[act][1] in desk.lot("note")
    desk.trade(500)
    desk.step(6, 2)
    assert len(desk.broker.placed()) == 2 and "lost track of SPY" in desk.alerts()

    def shown():
        view = desk.view()
        lot = view["lot"] or view["lots"][0]
        return lot["protected"], {row["last_known"] for row in lot["orders"]}, view["today"]["realized"]
    assert shown() == (False, {True}, None)
    desk.http.refused("post", f"/automation/lots/{desk.lot('id')}/settle", 422, typed="ok")
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    assert desk.lot("state") == "handed_over" and shown() == (False, {True}, None)


def test_a_cancel_in_the_app_counts_as_the_owners(desk):
    desk.bought()
    ref = next(row["ref"] for row in desk.http.orders()["open"] if row["order_type"] == "STOP")
    desk.http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")
    desk.step(6)
    assert desk.lot("state") == "lost_track" and len(desk.listed("STOP")) == 1


def test_shares_that_leave_without_an_order_are_noticed_after_the_lag(desk):
    desk.bought()
    desk.hold(5)
    desk.step(6)
    assert desk.lot("state") == "open"
    desk.step(live.POSITIONS_LAG.total_seconds())
    assert desk.lot("state") == "lost_track" and "expects 8" in desk.lot("note")


def test_a_split_overnight_ends_the_management(desk):
    desk.bought()
    desk.clock.set(datetime(2026, 12, 24, 14, 31, tzinfo=UTC))
    desk.hold(8, average=300.01)
    desk.step()
    assert desk.lot("state") == "lost_track" and "as after a split" in desk.lot("note")


ACTS = {
    "limits": ("put", "/accounts/{a}/execution/limits", {**LIMITS, "max_open_orders": 9}),
    "deactivate": ("post", "/accounts/{a}/execution/deactivate", {}),
    "disconnect": ("post", "/brokers/schwab/disconnect", {}),
    "ticket": ("post", "/accounts/{a}/orders/prepare", dict(side="buy", instrument="SPY", quantity=1, limit_price="600.10")),
    "contract": ("post", "/accounts/{a}/orders/prepare", dict(side="buy", instrument=CALL, quantity=1, limit_price="5.10")),
    "class": ("put", "/accounts/{a}/class", dict(account_class="retirement"))}


@pytest.mark.parametrize("act", ACTS)
def test_the_owner_takes_a_lot_over_with_typed_words_first(desk, act):
    desk.bought()
    method, path, body = ACTS[act]
    before = rows(desk.db, "SELECT * FROM live_risk_limits"), rows(desk.db, "SELECT * FROM live_execution_state")
    detail = desk.http.refused(method, path, 409, **body)
    assert detail["confirm_text"] == "HAND OVER SPY" and detail["hand_over"]["quantity"] == 8
    assert desk.lot("state") == "open" and before == (rows(desk.db, "SELECT * FROM live_risk_limits"), rows(desk.db, "SELECT * FROM live_execution_state"))
    assert desk.http.ok(method, path, **body, hand_over="hand over spy")["handed_over"] == dict(symbol="SPY")
    assert desk.lot("state") == "handed_over" and desk.listed("STOP")[0]["status"] == "WORKING"
    assert rows(desk.db, "SELECT mode FROM live_automation_runs") == [("observe",)]


def test_the_owner_trades_other_tickers_while_a_lot_runs(desk):
    """F7: a purchase and a sale by hand, and the position is sold by its own rules all the same."""
    desk.bought()
    assert desk.http.send(dict(side="buy", instrument="AAPL", quantity=5, limit_price="190.10"))["state"] == "accepted"
    assert desk.http.send(dict(side="sell", instrument="AAPL", quantity=5, limit_price="189.00"))["state"] == "accepted"
    assert "handed_over" not in desk.http.prepare(dict(side="sell", instrument="AAPL", quantity=1, limit_price="191"), hand_over="hand over spy")
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=3)
    closed(desk, "trailing_stop", "39.84")


def test_a_ticket_reviewed_while_the_lot_began_is_not_sent(desk, monkeypatch):
    """F3: the check at the start of the review found no lot yet."""
    desk.bought()
    with monkeypatch.context() as patch:
        patch.setattr(live, "release_lot", lambda *args: {})
        review = desk.http.prepare(dict(side="buy", instrument="SPY", quantity=1, limit_price="600.10"))
    assert "Live automation manages SPY in this account now. Prepare the order again." in desk.http.refused(
        "post", f"/orders/{review['intent']}/confirm", 409, consent=review["consent"], typed=review["confirm_text"])
    assert desk.lot("state") == "open" and len(desk.listed("LIMIT")) == 1


def test_an_answer_says_that_a_position_changed_hands_although_the_rest_failed(desk):
    desk.bought()
    body = dict(side="sell", instrument="SPY", quantity=8, limit_price="610", hand_over="hand over spy")
    review = desk.http.ok("post", "/accounts/{a}/orders/prepare", **body)
    assert review["handed_over"] == dict(symbol="SPY") and not review["can_confirm"]         # the stop still claims the shares
    with pytest.raises(live.HTTPException) as refused, live.and_says(dict(handed_over=dict(symbol="SPY"))):
        raise live.HTTPException(409, "No.")
    assert refused.value.detail == dict(message="No.", handed_over=dict(symbol="SPY"))
    lot, = desk.view()["lots"]
    assert lot["protected"] is False and {row["last_known"] for row in lot["orders"]} == {True}


def test_taking_over_a_position_that_still_buys_names_the_order(desk):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    words = "8 shares can still be bought, without a stop. Automation no longer cancels that buy: cancel it at Schwab."
    assert words in desk.http.refused("post", "/accounts/{a}/execution/deactivate", 409)["message"]
    assert words in desk.http.refused("post", f"/automation/lots/{desk.lot('id')}/settle", 422)
    assert words in desk.view()["lot"]["hand_over_note"]
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    assert words in desk.lot("note") and desk.listed("LIMIT")[0]["status"] == "WORKING"
    assert desk.view()["left_behind"][0]["text"] == f"SPY is yours now. {words}"


def copy(desk, table, key, **values):
    """A second row like the first."""
    with closing(sqlite3.connect(desk.db)) as connection, connection:
        connection.row_factory = sqlite3.Row
        row = dict(connection.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone(), **values)
        connection.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        return row["id"]


def second(desk):
    """Another account of the same login, with a run and a position in QQQ."""
    account = copy(desk, "live_accounts", desk.http.account, id="lv_" + "b" * 32, fingerprint="b" * 64, name="Second")
    run = copy(desk, "live_automation_runs", desk.run, id="la_" + "b" * 32, account=account)
    copy(desk, "live_automation_lots", desk.lot("id"), id="ll_" + "b" * 32, account=account, run=run, symbol="QQQ")


@pytest.mark.parametrize("act", ["disconnect", "claim"])
def test_one_text_takes_the_positions_of_several_accounts_over(desk, act):
    desk.bought()
    path, body = "/brokers/schwab/disconnect", {}
    if act == "claim":          # its second account is not in the login's list, so only the first one is named
        fingerprint = desk.http.ok("get", "/accounts")["accounts"][0]["fingerprint"]
        path, body = "/brokers/schwab/accounts", dict(accounts=[dict(fingerprint=fingerprint, account_class="retirement")])
    second(desk)
    wanted = "HAND OVER SPY QQQ" if act == "disconnect" else "HAND OVER SPY"
    assert desk.http.refused("post", path, 409, **body)["confirm_text"] == wanted
    if act == "disconnect":
        desk.http.refused("post", path, 409, hand_over="hand over spy")
    assert rows(desk.db, "SELECT DISTINCT state FROM live_automation_lots") == [("open",)]
    answer = desk.http.ok("post", path, 201 if act == "claim" else 200, **body, hand_over=wanted.lower())
    assert answer["handed_over"] == dict(symbol="SPY and QQQ" if act == "disconnect" else "SPY")
    assert rows(desk.db, "SELECT count(*) FROM live_automation_lots WHERE state='handed_over'") == [(2 if act == "disconnect" else 1,)]


def test_the_live_bar_gets_the_dangers_and_never_fails_for_them(desk):
    dangers = lambda: desk.http.ok("get", "/execution")["automation"]["alerts"]
    assert dangers() == []
    desk.bought()
    assert dangers() == []
    desk.broker.rest(order("SELL", "SPY", 8, "STOP", None, "570.00"))
    desk.step(6)
    (alert,) = dangers()
    assert (alert["account"], alert["name"]) == (desk.http.account, desk.view()["name"]) and "lost track of SPY" in alert["text"] and alert["action"]
    other = Http(desk.db, "other@example.test")
    assert other.ok("get", "/execution")["automation"]["alerts"] == []
    change(desk, "ALTER TABLE live_automation_orders RENAME TO gone")
    assert "could not be read" in dangers()[0]["text"]


@pytest.mark.parametrize("act", ["cancel-all", "liquidate"])
def test_cancel_all_and_a_liquidation_take_the_lot_over(desk, act):
    desk.bought()
    if act == "cancel-all":
        desk.http.ok("post", "/accounts/{a}/orders/cancel-all", typed="CANCEL ALL")
    else:
        plan = desk.http.ok("post", "/accounts/{a}/liquidate/prepare")
        assert desk.lot("state") == "open" and desk.view()["armed"]         # F12: the owner may still close the dialog
        desk.http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
        sold = {(leg["instrument"]["symbol"], leg["quantity"]) for row in desk.listed("MARKET") for leg in row["orderLegCollection"]}
        assert sold == {("AAPL", 100), ("SPY", 8)}
    assert desk.lot("state") == "handed_over"
    placed = len(desk.broker.placed())
    desk.trade(500)
    desk.step(6, 2)
    assert len(desk.broker.placed()) == placed


def pull(desk, patch, how="button"):
    """The kill switch, by its button or as a setting. Returns what takes it back."""
    if how == "button":
        desk.http.ok("post", "/execution/kill")
        return lambda: desk.http.ok("post", "/execution/rearm", typed="re-arm")
    patch.setenv("BULLWARD_LIVE_KILL_SWITCH", "1")
    return lambda: patch.delenv("BULLWARD_LIVE_KILL_SWITCH")


@pytest.mark.parametrize("how", ["button", "setting"])
def test_a_kill_stops_every_automatic_trade_and_keeps_the_stop(desk, monkeypatch, how):
    """Owner, December 24: it stops ALL automatic trades. The trail says sell, then the end of the session does."""
    desk.bought()
    release, writes = pull(desk, monkeypatch, how), len(desk.broker.writes)
    desk.rise()
    assert not desk.view()["armed"] and desk.view()["can_sell"] is False
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=3)
    assert len(desk.broker.writes) == writes and desk.lot("state", "remaining") == ("open", 8)
    assert desk.listed("STOP")[0]["status"] == "WORKING" and desk.view()["lot"]["protected"] and desk.view()["lot"]["halted"]
    assert "Automation does not sell 8 SPY by its rules, also not before the close." in desk.alerts()
    assert "cannot sell 8 SPY" not in desk.alerts() and "The stop is not touched." in desk.view()["lot"]["note"]
    desk.clock.set(datetime(2026, 12, 23, 20, 46, tzinfo=UTC))
    desk.trade(605)
    desk.step(passes=3)
    assert len(desk.broker.writes) == writes
    release()                       # and no more than that: a sale needs no re-arm of the account
    desk.trade(605)
    desk.step(31, 3)
    assert desk.lot("state") == "closed" and desk.held() == 0 and not desk.view()["armed"]


def test_a_kill_until_the_close_hands_the_position_over_with_its_stop(desk):
    desk.bought()
    desk.http.ok("post", "/execution/kill")
    desk.clock.set(datetime(2026, 12, 23, 20, 58, tzinfo=UTC))
    desk.trade(605)
    desk.step(passes=2)
    assert desk.lot("state") == "handed_over" and desk.listed("MARKET") == [] and desk.listed("STOP")[0]["status"] == "WORKING"
    assert left(desk)[0].startswith("SPY is yours now: it was not sold before the close, and the kill switch is on. A stop for 8 shares")


def test_a_kill_between_the_stop_and_the_sale_puts_the_stop_back(desk):
    """The stop is cancelled for a sale, and the switch is pulled before that sale is sent."""
    desk.bought()
    cancel = desk.broker.cancel

    def pulled(key):
        change(desk, "UPDATE live_execution_state SET killed=1, killed_at='x' WHERE scope='global'")
        return cancel(key)
    desk.broker.cancel = pulled
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=4)
    assert desk.listed("MARKET") == [] and [row["status"] for row in desk.listed("STOP")] == ["CANCELED", "WORKING"]
    assert desk.lot("state") == "open" and desk.view()["lot"]["protected"] and desk.held() == 8


def test_a_kill_ends_a_sale_that_still_waits_at_schwab(desk):
    """The market sale rests, as in a halt, with 3 of 8 sold. It is cancelled, and a stop protects the other 5."""
    desk.bought()
    desk.broker.place = lambda body: desk.broker.accept(body)
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=3)
    sale, = desk.listed("MARKET")
    desk.fills(sale, 3, 605)
    desk.step(6)
    assert desk.lot("state", "remaining") == ("closing", 5) and sale["status"] == "WORKING"
    desk.http.ok("post", "/execution/kill")
    assert sale["status"] == "WORKING"          # the switch itself cancels buys only
    desk.step(1, 4)
    assert sale["status"] == "CANCELED" and len(desk.listed("MARKET")) == 1
    stop = desk.listed("STOP")[-1]
    assert (stop["status"], stop["orderLegCollection"][0]["quantity"]) == ("WORKING", 5) and desk.lot("state") == "open"


def test_a_kill_during_a_buy_still_protects_what_it_bought(desk):
    """3 of 8 are bought. The kill cancels the rest, and the 3 get their stop."""
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    buy, = desk.listed("LIMIT")
    desk.fills(buy, 3)
    desk.http.ok("post", "/execution/kill")
    assert buy["status"] == "CANCELED"
    desk.step(6, 3)
    stop, = desk.listed("STOP")
    assert (stop["status"], stop["orderLegCollection"][0]["quantity"]) == ("WORKING", 3)
    assert desk.lot("state", "remaining") == ("open", 3) and desk.view()["lot"]["protected"] and desk.listed("MARKET") == []


def test_a_kill_does_not_keep_a_late_part_of_a_buy_from_its_stop(desk):
    """A halt still permits a second stop for newly confirmed shares."""
    buy = partly(desk)
    desk.step(31, 3)
    first, = desk.listed("STOP")
    desk.http.ok("post", "/execution/kill")
    buy.update(filledQuantity=0)
    desk.fills(buy, 8)
    desk.hold(8)
    desk.broker.cancel = desk.broker.cancelled
    for wait in (6, 1, 1, 1):
        desk.trade(600.0)
        desk.step(wait)
    assert first["status"] == "WORKING" and desk.listed("MARKET") == [] and desk.lot("bought", "remaining") == (8, 8)
    assert stops(desk) == [("WORKING", 3), ("WORKING", 5)]


def test_kill_new_risk_cancels_working_buys_and_allows_protection_and_flattening(desk):
    buy = partly(desk)
    desk.broker.cancel = desk.broker.cancelled
    desk.broker.place = desk.market
    status = desk.http.ok("post", "/execution/kill", mode="kill_new_risk")["status"]
    assert status["kill"]["on"] and status["kill"]["mode"] == "kill_new_risk"
    assert buy["status"] == "CANCELED"
    desk.step(6, 3)
    assert stops(desk) == [("WORKING", 3)]
    view = desk.view()
    assert not view["armed"] and view["can_sell"] and view["lot"]["protected"] and not view["lot"]["halted"]
    desk.clock.set(datetime(2026, 12, 23, 20, 46, tzinfo=UTC))
    desk.trade(605)
    desk.step(1, 4)
    assert desk.lot("state", "remaining") == ("closed", 0)
    assert len(desk.listed("MARKET")) == 1 and len(desk.listed("LIMIT")) == 1


def made(desk):
    return desk.http.ok("get", "/execution")["automation"]["positions"]


def test_every_position_that_automation_made_is_named(desk):
    assert made(desk) == []
    desk.bought()
    row, = made(desk)
    assert (row["account"], row["symbol"], row["quantity"], row["automation"]) == (desk.http.account, "SPY", 8, True)
    assert row["text"] == f"A stop for 8 shares rests at Schwab at ${desk.lot('stop_price')}."
    answer = desk.http.ok("post", "/execution/kill")
    assert answer["status"]["automation"]["positions"] == made(desk) == [row]
    assert "does not sell 8 SPY" in answer["status"]["automation"]["alerts"][0]["text"] and "sells nothing" in answer["notes"][0]


def test_another_profile_stops_automation_but_is_not_told_its_positions(desk):
    desk.bought()
    other = Http(desk.db, "other@example.test")
    assert other.ok("get", "/execution")["automation"]["positions"] == []
    assert other.ok("post", "/execution/kill")["status"]["automation"] == dict(alerts=[], positions=[])
    assert desk.view()["can_sell"] is False and made(desk)[0]["symbol"] == "SPY"


def test_a_position_that_was_handed_over_is_named_while_the_account_holds_it(desk):
    desk.bought()
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop", lot="hand_over")
    row, = made(desk)
    assert (row["quantity"], row["automation"]) == (8, False) and row["text"].startswith("A stop for 8 shares rests at Schwab at $")
    desk.clock.advance(live.UNREAD.total_seconds() + 1)
    assert made(desk)[0]["text"].endswith("Look whether it is still there.")
    desk.clock.advance(-live.UNREAD.total_seconds() - 1)
    desk.hold(0)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk)[0]["quantity"] == 8           # Schwab's positions can be late, so an early read says nothing
    desk.hold(8)
    desk.clock.advance(live.POSITIONS_LAG.total_seconds() + 5)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk)[0]["quantity"] == 8
    desk.hold(5)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk)[0]["quantity"] == 5
    desk.hold(0)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk) == []
    desk.hold(20)                                   # bought by hand later
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk) == []


def test_a_position_taken_over_while_its_buy_rests_is_named_with_all_it_gets(desk):
    """Review M1: 3 of 8 are bought when the owner takes it over, and the other 5 arrive later."""
    buy = partly(desk)
    desk.http.ok("get", "/accounts/{a}/orders")
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    assert [(row["quantity"], row["automation"]) for row in made(desk)] == [(3, False)]
    assert "5 more shares can still be bought" in made(desk)[0]["text"]
    desk.clock.advance(live.POSITIONS_LAG.total_seconds() + 5)
    buy.update(filledQuantity=0)
    desk.fills(buy, 8)
    desk.hold(3)                                    # Schwab's positions follow later
    desk.http.ok("get", "/accounts/{a}/orders")
    assert [row["quantity"] for row in made(desk)] == [8] and desk.lot("bought", "remaining") == (8, 8)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk)[0]["quantity"] == 8           # counted once
    desk.hold(6)
    desk.clock.advance(live.POSITIONS_LAG.total_seconds() + 5)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk)[0]["quantity"] == 6


def test_a_position_taken_over_before_its_buy_filled_is_named(desk):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    row, = made(desk)
    assert (row["quantity"], row["automation"]) == (0, False) and "8 shares can still be bought" in row["text"]
    desk.fills(desk.listed("LIMIT")[0], 8)
    desk.http.ok("get", "/accounts/{a}/orders")
    assert made(desk)[0]["quantity"] == 8


def test_a_buy_that_never_got_a_final_answer_is_named(desk):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    change(desk, "UPDATE live_order_intents SET state='unknown' WHERE role='entry'")
    change(desk, "UPDATE live_automation_lots SET state='closed', closed_at=?", desk.clock.now().isoformat())
    row, = made(desk)
    assert (row["quantity"], row["automation"]) == (0, False) and "8 shares can still be bought" in row["text"]


def test_a_mistake_in_the_list_never_stops_an_order_or_the_kill(desk, monkeypatch):
    """Review M2: the list is for the display only."""
    desk.bought()
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop", lot="hand_over")
    monkeypatch.setattr(live, "_still_held", lambda *_: 1 / 0)
    answer = desk.http.ok("post", "/execution/kill")["accounts"][0]
    assert "problem" not in answer and answer["read"]
    desk.http.ok("get", "/accounts/{a}/orders")


def test_a_sale_claimed_just_before_the_kill_is_not_sent(desk, monkeypatch):
    """Review L1: the kill comes between the claim and the request. The stop goes back."""
    desk.bought()
    claim = live._claim_for_run

    def claimed(*args):
        out = claim(*args)
        if args[2] == "exit":
            change(desk, "UPDATE live_execution_state SET killed=1, killed_at='x' WHERE scope='global'")
        return out
    monkeypatch.setattr(live, "_claim_for_run", claimed)
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=4)
    assert desk.listed("MARKET") == [] and [row["status"] for row in desk.listed("STOP")] == ["CANCELED", "WORKING"]
    assert desk.lot("state", "remaining") == ("open", 8) and "is tried again" not in desk.view()["lot"]["note"]


def test_a_lost_position_is_named_as_lost(desk):
    desk.bought()
    desk.hold(12)
    desk.step(6)
    assert desk.lot("state") == "lost_track"
    row, = made(desk)
    assert (row["automation"], row["lost"]) == (False, True)


def test_positions_that_cannot_be_read_are_not_shown_as_none(desk):
    desk.bought()
    change(desk, "ALTER TABLE live_automation_lots RENAME TO gone")
    assert made(desk) is None and desk.http.ok("post", "/execution/kill")["status"]["automation"]["positions"] is None


def test_a_kill_works_whatever_state_automation_is_in(desk):
    """Its one statement needs no table of automation."""
    desk.bought()
    with closing(sqlite3.connect(desk.db)) as connection:
        for table in ("events", "orders", "lots", "runs"):
            connection.execute(f"ALTER TABLE live_automation_{table} RENAME TO gone_{table}")
    desk.http.ok("post", "/execution/kill")
    assert rows(desk.db, "SELECT killed FROM live_execution_state WHERE scope='global'") == [(1,)]


def test_a_halt_at_the_flatten_keeps_the_stop_and_hands_the_lot_over(desk):
    desk.bought()
    desk.clock.set(datetime(2026, 12, 23, 20, 46, tzinfo=UTC))
    desk.broker.quotes["SPY"]["quoteTime"] = desk.clock.ms(300)
    writes = len(desk.broker.writes)
    desk.step(passes=2)
    assert desk.lot("state") == "open" and "may be halted" in desk.alerts()
    desk.clock.set(datetime(2026, 12, 23, 20, 58, tzinfo=UTC))
    desk.step()
    assert desk.lot("state") == "handed_over" and len(desk.broker.writes) == writes
    text = ("SPY is yours now: automation could not sell it before the close. A stop for 8 shares rests at Schwab at "
            f"${desk.lot('stop_price')}.")
    assert left(desk) == [text] and desk.view()["lots"][0]["exit_reason"] == "not sold before the close"
    (row,) = desk.view()["left_behind"]
    assert row == dict(lot=desk.lot("id"), symbol="SPY", quantity=8, text=text, hand_over_text="HAND OVER SPY")
    desk.http.ok("post", f"/automation/lots/{row['lot']}/settle", typed="hand over spy")
    assert left(desk) == [] and desk.view()["lots"][0]["exit_reason"] == "not sold before the close"
    desk.http.refused("post", f"/automation/lots/{row['lot']}/settle", 409, typed="hand over spy")


def left(desk):
    """The texts about positions that automation let go of. Each one is an alert, word for word, here and on every LIVE page."""
    view = desk.view()
    texts = [row["text"] for row in view["left_behind"]]
    bar = [alert["text"] for alert in desk.http.ok("get", "/execution")["automation"]["alerts"]]
    assert set(texts) <= {alert["text"] for alert in view["alerts"] if alert["level"] == "danger"} and set(texts) <= set(bar)
    return texts


def test_a_position_left_without_a_stop_for_certain_stays_an_alert(desk):
    """F8: at the close the cancel of the stop is under way, and the sale could not be sent. The run was stopped before."""
    desk.bought()
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
    desk.broker.cancel = lambda key: httpx.Response(200)
    desk.clock.set(datetime(2026, 12, 23, 20, 57, 40, tzinfo=UTC))
    desk.trade(600.0)
    desk.step(passes=2)
    assert desk.lot("state") == "closing"
    desk.step(21)
    assert desk.lot("state") == "closing"           # Schwab may still answer the cancel
    desk.step(10)
    warned = "could not sell it before the close. The stop at Schwab is being cancelled, so nothing may protect the 8 shares."
    assert desk.lot("state") == "handed_over" and warned in desk.alerts()
    assert warned in str(desk.http.ok("get", "/execution")["automation"])
    desk.clock.set(datetime(2026, 12, 24, 14, 29, tzinfo=UTC))
    assert warned in desk.alerts()
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    assert warned not in str(desk.http.ok("get", "/automation"))
    change(desk, "UPDATE live_automation_lots SET left_behind=?", warned)
    assert warned in str(desk.http.ok("get", "/automation"))
    desk.clock.set(datetime(2026, 12, 24, 14, 31, tzinfo=UTC))
    assert warned not in str(desk.http.ok("get", "/automation"))


def test_an_expired_sign_in_leaves_the_lot_behind_its_stop(desk):
    desk.bought()
    client = schwab.get_client()
    client._save({**client._load(), "refresh_expires_at": desk.clock.now().timestamp() - 1})
    desk.broker.broken.add("/trader/v1/accounts/accountNumbers")
    writes = len(desk.broker.writes)
    desk.clock.advance(5)
    desk.trade(580)
    desk.step(6, 2)
    assert len(desk.broker.writes) == writes and "Connect Schwab again" in str(desk.view()["alerts"])


def test_an_event_calendar_that_cannot_be_read_stops_buys_and_not_exits(desk, monkeypatch):
    desk.bought()

    def broken():
        raise ValueError("calendar")
    monkeypatch.setattr(exits, "load_event_calendar", broken)
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=3)
    closed(desk, "trailing_stop", "39.84")
    desk.candle()
    desk.candle()
    with pytest.raises(auto.Refused, match="cannot be read"), auto._reading(desk.db) as db:
        auto._may_enter(db, db.execute("SELECT * FROM live_automation_runs").fetchone(), "SPY", desk.clock.now())


def test_an_error_in_the_engine_is_said_and_goes_with_its_cause(desk, monkeypatch):
    desk.bought()
    with monkeypatch.context() as patch:
        patch.setattr(auto, "_judge", lambda *args: 1 / 0)
        desk.step(6)
        assert "An error in Bullward (ZeroDivisionError) keeps automation from" in desk.alerts()
    desk.step(6)
    assert desk.view()["alerts"] == []


# ------------------------------------------------------------------------------- round 3: what the page may say

def shown(desk):
    lot = desk.view()["lot"]
    return lot["protected"], {row["last_known"] for row in lot["orders"]}


def test_a_stop_counts_only_while_schwab_can_be_read(desk):
    """Schwab answers 500 and its stop is cancelled there: nothing green, and an alert on every LIVE page."""
    desk.bought()
    seen = desk.view()["lot"]["checked_at"]
    assert shown(desk) == (True, {False}) and desk.clock.now() - datetime.fromisoformat(seen) < timedelta(seconds=10)
    desk.broker.broken |= {ACCOUNT, ACCOUNT + "/orders"}
    desk.listed("STOP")[0].update(status="CANCELED", remainingQuantity=0)
    desk.step(60)
    assert shown(desk)[0]
    desk.step(61)
    at = datetime.fromisoformat(seen).astimezone(EASTERN)
    words = f"Schwab could not be read since {at:%-I:%M %p} ET. Check your SPY stop there."
    assert shown(desk) == (False, {True}) and desk.view()["lot"]["checked_at"] == seen
    assert words in desk.alerts() and words in str(desk.http.ok("get", "/execution")["automation"])
    assert f"When Schwab was last read, at {at:%-I:%M %p} ET, a stop for 8 shares rested there" in desk.view()["lot"]["hand_over_note"]
    desk.clock.advance(86400)
    assert f"since Dec 23, {at:%-I:%M %p} ET" in desk.alerts()


def test_a_stop_does_not_count_while_the_engine_stands_still(desk):
    desk.bought()
    desk.clock.advance(live.LEASE_SECONDS + 1)
    assert shown(desk) == (False, {False}) and "Live automation is not running. Only a stop at Schwab looks after 8 SPY." in desk.alerts()


def test_a_buy_that_cannot_be_followed_is_an_alert_too(desk):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    desk.broker.broken |= {ACCOUNT, ACCOUNT + "/orders"}
    desk.step(121)
    assert "Check your SPY position there." in desk.alerts()


def test_a_stop_that_is_being_cancelled_does_not_count(desk):
    desk.bought()
    desk.broker.cancel = lambda key: httpx.Response(200)
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step(passes=2)
    assert desk.lot("state") == "closing" and desk.listed("STOP")[0]["status"] == "WORKING" and shown(desk) == (False, {False})
    assert next(row for row in desk.view()["lot"]["orders"] if row["purpose"] == "Stop at Schwab")["cancelling"]
    assert "The stop at Schwab is being cancelled, so nothing may protect the 8 shares." in desk.view()["lot"]["hand_over_note"]


def test_can_sell_follows_the_locks_of_a_sale(desk):
    desk.bought()
    assert desk.view()["can_sell"] is True
    desk.http.ok("post", "/execution/kill")
    assert desk.view()["can_sell"] is False
    desk.http.ok("post", "/execution/rearm", typed="re-arm")
    assert desk.view()["can_sell"] is True
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    assert desk.view()["can_sell"] is False


def test_a_position_whose_buy_still_rests_says_so_and_stays_a_warning_after_a_take_over(desk):
    """3 of 8 are bought and protected, the cancel of the rest has no effect, and the owner takes over."""
    buy = partly(desk)
    desk.step(31, 3)
    note = (f"A stop for 3 shares rests at Schwab at ${desk.lot('stop_price')}. 5 more shares can still be bought, without a stop. "
            "Automation no longer cancels that buy: cancel it at Schwab.")
    lot = desk.view()["lot"]
    assert (lot["can_still_fill"], lot["hand_over_note"], lot["protected"]) == (5, note, True)
    assert note in desk.http.refused("post", "/accounts/{a}/execution/deactivate", 409)["message"]
    answer = desk.http.ok("post", f"/automation/runs/{desk.run}/stop", lot="hand_over")
    assert answer["lots"][0]["hand_over_note"] == note and answer["lots"][0]["can_still_fill"] == 5
    assert left(desk) == [f"SPY is yours now. {note}"] and desk.view()["today"]["stopped"].startswith("SPY is yours now")
    buy.update(status="CANCELED", remainingQuantity=0)
    desk.http.orders()
    assert desk.view()["lots"][0]["can_still_fill"] == 0
    desk.clock.set(datetime(2026, 12, 24, 14, 31, tzinfo=UTC))
    assert desk.http.ok("get", "/automation")["runs"] == [] and desk.http.ok("get", "/execution")["automation"]["alerts"] == []


def test_all_shares_sold_while_the_buy_rests_is_not_called_managing(desk):
    partly(desk)
    desk.step(31, 3)
    desk.fills(desk.listed("STOP")[0], price=598.0)
    desk.step(6)
    assert desk.view()["sentence"] == "Sold all of its SPY. Its buy still rests at Schwab and can bring 5 more."
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    assert "cannot sell" not in desk.alerts()


def test_a_take_over_during_the_sale_says_that_the_stop_is_gone(desk):
    """The stop was cancelled for a sale that did not go out yet."""
    desk.bought()
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step()
    assert desk.lot("state", "exit_reason") == ("closing", "trailing_stop") and desk.listed("STOP")[0]["status"] == "CANCELED"
    assert "nothing may protect the 8 shares" in desk.http.refused("post", "/accounts/{a}/execution/deactivate", 409)["message"]
    desk.http.ok("post", "/accounts/{a}/execution/deactivate", hand_over="hand over spy")
    assert "nothing may protect the 8 shares" in left(desk)[0] and desk.view()["lots"][0]["exit_reason"] == "you took it over"


def test_a_take_over_with_its_stop_in_place_needs_no_warning(desk):
    desk.bought()
    assert desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")["left_behind"] == []
    assert left(desk) == [] and "A stop for 8 shares rests at Schwab" in desk.view()["lots"][0]["note"]


@pytest.mark.parametrize("sold", [True, False])
def test_a_liquidation_that_sells_nothing_leaves_a_warning(desk, sold):
    desk.bought()
    plan = desk.http.ok("post", "/accounts/{a}/liquidate/prepare")
    if not sold:
        desk.refuse("MARKET")
    desk.http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert [("nothing may protect the 8 shares" in text) for text in left(desk)] == ([] if sold else [True])


def test_a_position_whose_buy_was_never_answered_stays_open_and_alerts(desk):
    """L4: the shares of a lost buy were adopted and sold by the stop."""
    def lost(body):
        if body["orderType"] == "STOP":
            return desk.market(body)
        desk.hold(3)
        return httpx.ReadTimeout("x")
    desk.broker.place = lost
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6)
    desk.clock.advance(6)
    desk.fills(desk.listed("STOP")[0], price=598.0)
    desk.step(6)
    assert desk.lot("state", "bought", "remaining") == ("open", 3, 0)
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
    words = "More shares can still arrive before the buy is final."
    assert words in desk.alerts() and words in str(desk.http.ok("get", "/execution")["automation"])
    desk.clock.advance(live.POSITIONS_LAG.total_seconds())
    intent = rows(desk.db, "SELECT id FROM live_order_intents WHERE state='unknown'")[0][0]
    desk.http.ok("post", f"/orders/{intent}/resolve", resolution="not_placed", typed="RESOLVE BUY 8 SPY")
    assert words not in str(desk.http.ok("get", "/automation"))


# ------------------------------------------------------------------------------- round 3: no stop goes unless a sale could follow

def deletes(desk):
    return sum(method == "DELETE" for method, _, _ in desk.broker.writes)


def partial(desk):
    """Schwab says that its order list is cut off."""
    real = live._snapshot

    async def cut(account, owner=True):
        return replace(await real(account, owner), orders_complete=False)
    return cut


DOUBT = dict(date=lambda desk, patch: setattr(desk.broker, "ahead", None), clock=lambda desk, patch: setattr(desk.broker, "ahead", 10),
             orders=lambda desk, patch: patch.setattr(live, "_snapshot", partial(desk)),
             nameless=lambda desk, patch: desk.broker.orders[-1].update(orderLegCollection=[
                 dict(leg, instrument={"assetType": "EQUITY"}) for leg in desk.broker.orders[-1]["orderLegCollection"]]))


@pytest.mark.parametrize("doubt", ["date", "clock", "orders"])
def test_the_stop_stays_while_schwabs_facts_would_refuse_the_sale(desk, monkeypatch, doubt):
    desk.bought()
    desk.rise()
    DOUBT[doubt](desk, monkeypatch)
    for _ in range(3):
        desk.clock.advance(31)
        desk.trade(605)
        desk.step(1, 2)
    assert deletes(desk) == 0 and desk.lot("state") == "open" and desk.listed("STOP")[0]["status"] == "WORKING"
    assert "should be sold now (the trailing stop), but it cannot be." in desk.alerts()
    assert "The stop is not touched." in desk.alerts()


@pytest.mark.parametrize("doubt", ["date", "clock", "orders", "shares"])
def test_the_gateway_asks_again_before_a_stop_goes(desk, monkeypatch, doubt):
    """On facts it reads itself, whatever the engine checked."""
    desk.bought()
    desk.hold(5) if doubt == "shares" else DOUBT[doubt](desk, monkeypatch)
    stop = rows(desk.db, "SELECT intent FROM live_automation_orders WHERE purpose='protect'")[0][0]
    with pytest.raises(live.HTTPException, match="The stop was not cancelled. "):
        asyncio.run(live.cancel_for_run(desk.db, desk.run, stop))
    assert deletes(desk) == 0 and rows(desk.db, "SELECT cancel_requested_at FROM live_automation_orders WHERE intent=?", stop) == [(None,)]


def test_a_stop_that_ended_by_itself_is_never_marked_as_cancelled_here(desk):
    desk.bought()
    desk.listed("STOP")[0].update(status="CANCELED", remainingQuantity=0)
    stop = rows(desk.db, "SELECT intent FROM live_automation_orders WHERE purpose='protect'")[0][0]
    assert asyncio.run(live.cancel_for_run(desk.db, desk.run, stop)) is False and deletes(desk) == 0
    desk.step(6)
    assert desk.lot("state") == "lost_track"


@pytest.mark.parametrize("mode", ["observe", "armed"])
@pytest.mark.parametrize("doubt", ["date", "clock", "nameless"])
def test_nothing_is_bought_that_could_not_be_sold_again(desk, monkeypatch, doubt, mode):
    desk.armed() if mode == "armed" else desk.create().seed()
    if doubt == "nameless":
        desk.broker.rest(order("SELL", "AAPL", 1, price="250.00"))
    DOUBT[doubt](desk, monkeypatch)
    desk.candle()
    desk.step()
    outcome, reason = desk.jobs()[-1]
    assert outcome == "refused" and reason.startswith("Nothing is bought that could not be sold again.") and desk.broker.placed() == []


@pytest.mark.parametrize("doubt", ["date", "clock", "nameless"])
def test_the_gateway_refuses_a_buy_that_could_not_be_sold_again(desk, monkeypatch, doubt):
    desk.create().seed()
    desk.candle()
    desk.step()
    desk.arm()
    job, buy = decision(desk), live.ticket("buy", "SPY", 8, "limit", live.Decimal("600.32"), None, "day", "normal", None)
    if doubt == "nameless":
        desk.broker.rest(order("SELL", "AAPL", 1, price="250.00"))
    DOUBT[doubt](desk, monkeypatch)
    with pytest.raises(live.HTTPException, match="could not be sold again"):
        submit(desk, "entry", buy, job=job)
    assert desk.broker.placed() == []


def grown(desk):
    """3 of 8 bought and protected. Then the rest is filled, in Schwab's order list only."""
    buy = partly(desk)
    desk.step(31, 3)
    desk.broker.cancel = desk.broker.cancelled
    buy.update(desk.broker.fill(8, 600.02, desk.clock.text()))
    desk.trade(600.0)
    return [(row["status"], row["orderLegCollection"][0]["quantity"]) for row in desk.listed("STOP")]


def test_a_stop_for_a_part_stays_until_the_positions_show_all_shares(desk):
    assert grown(desk) == [("WORKING", 3)]
    before = deletes(desk)
    for _ in range(3):
        desk.step(6)
        desk.trade(600.0)
    assert desk.lot("bought") == 8 and deletes(desk) == before
    desk.hold(8)
    desk.step(6)
    desk.trade(600.0)
    desk.step(1, 3)
    assert stops(desk) == [("WORKING", 3), ("WORKING", 5)]


def test_a_stop_for_a_part_stays_while_the_positions_show_another_number(desk):
    """The first stop sold 1 of its 3, and the positions still show that share: 7 are there for certain, but not exactly."""
    grown(desk)
    stop, before = desk.listed("STOP")[0], deletes(desk)
    desk.fills(stop, 1, 598.0)
    desk.hold(8)
    desk.trade(600.0)
    desk.step(6, 2)
    assert desk.lot("bought", "remaining") == (8, 7) and deletes(desk) == before
    desk.hold(7)
    desk.trade(600.0)
    desk.step(6)
    assert deletes(desk) == before and stops(desk) == [("WORKING", 3), ("WORKING", 5)]


def test_a_stop_for_a_part_stays_during_a_halt(desk):
    """All shares are there, but nothing could be sold now, and so nothing may take the first stop away."""
    grown(desk)
    desk.hold(8)
    before = deletes(desk)
    desk.broker.quotes["SPY"]["quoteTime"] = desk.clock.ms(300)
    desk.step(6, 3)
    assert desk.lot("remaining") == 8 and deletes(desk) == before and stops(desk) == [("WORKING", 3), ("WORKING", 5)]


def test_exit_rules_that_fail_cost_neither_the_stop_nor_the_flatten(desk, monkeypatch):
    def broken(**given):
        raise ValueError("Bars must start after last_bar.")
    monkeypatch.setattr(auto.signal_core, "exit_step", broken)
    desk.armed().candle()
    desk.step()
    desk.step(1, 2)
    desk.step(6)
    assert desk.lot("state") == "open" and shown(desk)[0] and "An error in Bullward (ValueError)" in desk.alerts()
    desk.clock.set(datetime(2026, 12, 23, 20, 44, tzinfo=UTC))
    desk.trade(600.0)
    desk.step()
    assert desk.lot("state") == "open"
    desk.step(61)
    desk.trade(600.0)
    desk.step(1, 3)
    closed(desk, "session_flatten", "-0.16")


def taken_away(desk):
    """The stop is cancelled for a sale that did not go out yet."""
    desk.bought()
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.step()
    assert [row["status"] for row in desk.listed("STOP")] == ["CANCELED"] and desk.listed("MARKET") == []


def test_switching_automation_off_during_a_sale_puts_the_stop_back(desk):
    """M3: and nothing else. The sale needs every lock."""
    taken_away(desk)
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    for _ in range(3):
        desk.step(6)
        desk.trade(605)
    assert [row["status"] for row in desk.listed("STOP")] == ["CANCELED", "WORKING"] and desk.listed("MARKET") == []
    assert desk.lot("state") == "open" and shown(desk)[0]
    old, new = desk.listed("STOP")
    assert (old["stopPrice"], old["orderLegCollection"][0]["quantity"]) == (new["stopPrice"], new["orderLegCollection"][0]["quantity"])


@pytest.mark.parametrize("lock, price, taken, allowed", [
    ("automation_setting", None, True, True), ("setting", None, True, False), ("automation_code", None, True, False), ("code", None, True, False),
    ("lease", None, True, False), ("both", None, True, True), ("settings", None, True, False), ("automation_setting", "590.00", True, False),
    ("automation_setting", None, False, False)])
def test_only_the_stop_that_was_taken_away_goes_back_without_the_setting(desk, monkeypatch, lock, price, taken, allowed):
    if taken:
        taken_away(desk)
    else:
        desk.refuse("STOP")
        desk.armed().candle()
        desk.step(passes=2)
        desk.step(6, 6)
        desk.broker.place = desk.market
    stop = live.ticket("sell", "SPY", 8, "stop", None, live.Decimal(price or desk.lot("stop_price")), "gtc", "normal", None)
    if lock == "settings":
        set_env(BULLWARD_LIVE_AUTOMATION=0, BULLWARD_LIVE_EXECUTION=0)
    for name in {"both": ("automation_setting", "lease"), "settings": ()}.get(lock, (lock,)):
        CLOSED[name](desk, monkeypatch)
    placed, desk.clock.start = len(desk.broker.placed()), desk.clock.start + timedelta(seconds=1)
    if allowed:
        assert submit(desk, "protect", stop, lot=desk.lot("id"))["state"] == "accepted"
    else:
        with pytest.raises(live.HTTPException) as refused:
            submit(desk, "protect", stop, lot=desk.lot("id"))
        assert refused.value.status_code == 423 and len(desk.broker.placed()) == placed
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    with pytest.raises(live.HTTPException) as refused:
        submit(desk, "exit", live.ticket("sell", "SPY", 8, "market", None, None, "day", "normal", None), lot=desk.lot("id"))
    assert "automation_setting" in {row["id"] for row in refused.value.detail["locks"]}


# ------------------------------------------------------------------------------- the last review: the stop comes back, and only that one

def stops(desk):
    return [(row["status"], row["orderLegCollection"][0]["quantity"]) for row in desk.listed("STOP")]


def later(desk, passes=3, price=605):
    for _ in range(passes):
        desk.clock.advance(6)
        desk.trade(price)
        desk.step()


@pytest.mark.parametrize("doubt", ["date", "clock"])
def test_a_doubt_that_begins_after_the_cancel_does_not_keep_the_stop_away(desk, monkeypatch, doubt):
    """R4: the sale waits for a clean read, the stop does not. Once Schwab is certain again, the rest is sold."""
    taken_away(desk)
    with monkeypatch.context() as patch:
        DOUBT[doubt](desk, patch)
        later(desk)
        assert stops(desk) == [("CANCELED", 8), ("WORKING", 8)] and desk.listed("MARKET") == [] and desk.lot("state") == "open"
        old, new = desk.listed("STOP")
        assert old["stopPrice"] == new["stopPrice"] and deletes(desk) == 1
    desk.broker.ahead = 0
    later(desk, 12)
    assert desk.lot("state", "exit_reason") == ("closed", "trailing_stop") and desk.held() == 0


def test_the_stop_waits_while_the_order_list_is_cut_off(desk, monkeypatch):
    """A sale could be in the missing part, and nothing says so."""
    taken_away(desk)
    with monkeypatch.context() as patch:
        DOUBT["orders"](desk, patch)
        later(desk)
        assert stops(desk) == [("CANCELED", 8)] and "Schwab listed only a part of the orders" in desk.alerts()
    later(desk, 12)
    assert desk.lot("state", "exit_reason") == ("closed", "trailing_stop")


def by_hand(desk, filled, behind=0):
    """The owner sells at Schwab in those seconds, by a clock that ours is ``behind``. The positions do not show it yet."""
    row, at = order("SELL", "SPY", 8, price="604.00"), (desk.clock.now() + timedelta(seconds=behind)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    if filled:
        row.update(desk.broker.fill(8, 604.0, at))
    desk.broker.rest(row, enteredTime=at)


@pytest.mark.parametrize("filled", [True, False])
@pytest.mark.parametrize("ahead", [-10, None])
def test_the_stop_does_not_come_back_for_shares_sold_while_our_clock_is_behind(desk, ahead, filled):
    """Review 4, Q2: a list that ends at our own now leaves out an order from what is still the future here."""
    taken_away(desk)
    desk.broker.ahead = ahead
    by_hand(desk, filled, behind=10)
    later(desk)
    assert stops(desk) == [("CANCELED", 8)] and desk.lot("state") == "lost_track"


def test_a_lot_without_a_track_names_the_stop_that_still_rests(desk):
    """Review 4, Q2: nothing cancels it, so the owner has to know about it."""
    desk.bought()
    desk.hold(0)
    by_hand(desk, True)
    later(desk)
    assert desk.lot("state") == "lost_track" and stops(desk) == [("WORKING", 8)]
    assert "Automation's stop for 8 SPY may still be open at Schwab. Cancel it there if you hold fewer." in desk.alerts()


UNCERTAIN = dict(
    fewer=lambda desk: desk.hold(5), gone=lambda desk: desk.hold(0), sold=lambda desk: by_hand(desk, True), selling=lambda desk: by_hand(desk, False),
    unread=lambda desk: desk.broker.broken.add(ACCOUNT), unlisted=lambda desk: desk.broker.broken.add(ACCOUNT + "/orders"),
    nameless=lambda desk: (desk.broker.rest(order("SELL", "AAPL", 1, price="250.00")), DOUBT["nameless"](desk, None)))


@pytest.mark.parametrize("ahead", [None, 10])
@pytest.mark.parametrize("why", list(UNCERTAIN))
def test_the_stop_comes_back_only_for_shares_that_are_there(desk, why, ahead):
    """Whatever the clock says, nothing may sell more than the account shows and no other order claims."""
    taken_away(desk)
    desk.broker.ahead, placed = ahead, len(desk.broker.placed())
    UNCERTAIN[why](desk)
    stop = live.ticket("sell", "SPY", 8, "stop", None, live.Decimal(desk.lot("stop_price")), "gtc", "normal", None)
    with pytest.raises(live.HTTPException) as refused:
        submit(desk, "protect", stop, lot=desk.lot("id"))
    assert refused.value.status_code == 409 and len(desk.broker.placed()) == placed


def test_a_stop_that_was_never_taken_away_waits_for_a_clean_read(desk):
    desk.refuse("STOP")
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6)
    desk.broker.place, desk.broker.ahead = desk.market, None
    placed = len(desk.broker.placed())
    stop = live.ticket("sell", "SPY", 8, "stop", None, live.Decimal(desk.lot("stop_price")), "gtc", "normal", None)
    with pytest.raises(live.HTTPException, match="what time it is there"):
        submit(desk, "protect", stop, lot=desk.lot("id"))
    assert len(desk.broker.placed()) == placed


def replacing(desk):
    """Create a cancelled partial stop before the engine sees the latest entry fill."""
    grown(desk)
    desk.hold(8)
    [(intent,)] = rows(desk.db, "SELECT intent FROM live_automation_orders WHERE purpose='protect'")
    assert asyncio.run(live.cancel_for_run(desk.db, desk.run, intent, selling=False))
    assert stops(desk) == [("CANCELED", 3)]


@pytest.mark.parametrize("cause", ["setting", "clock"])
def test_what_comes_back_covers_no_more_than_the_stop_did(desk, cause):
    """R3: while a lock is closed only the cancelled quantity can be restored."""
    replacing(desk)
    set_env(BULLWARD_LIVE_AUTOMATION=0) if cause == "setting" else setattr(desk.broker, "ahead", 10)
    later(desk, 21, price=600.0)
    assert stops(desk) == [("CANCELED", 3), ("WORKING", 3)]
    assert "8 SPY has no working stop for all of it there" in desk.alerts()
    set_env()
    desk.broker.ahead = 0
    retry = desk.view()["lot"]["protection_retry"]
    if retry:
        desk.clock.set(datetime.fromisoformat(retry["next_at"]))
    later(desk, 4, price=600.0)
    assert stops(desk) == [("CANCELED", 3), ("WORKING", 3), ("WORKING", 5)]


def test_a_stop_that_ended_after_it_came_back_does_not_come_back_again(desk):
    """R3: only the newest stop counts, not any stop that automation cancelled at some time."""
    taken_away(desk)
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    later(desk)
    assert stops(desk) == [("CANCELED", 8), ("WORKING", 8)]
    desk.listed("STOP")[1].update(status="EXPIRED", remainingQuantity=0)
    later(desk, 20)
    assert stops(desk) == [("CANCELED", 8), ("EXPIRED", 8)] and desk.lot("state") == "open"
    assert "Not protected at Schwab: 8 SPY" in desk.alerts()


def test_a_stop_that_schwab_refuses_to_put_back_is_tried_again(desk):
    taken_away(desk)
    set_env(BULLWARD_LIVE_AUTOMATION=0)
    desk.refuse("STOP")
    later(desk, 1)
    assert stops(desk) == [("CANCELED", 8)]
    desk.broker.place = desk.market
    later(desk)
    assert stops(desk) == [("CANCELED", 8), ("WORKING", 8)]


@pytest.mark.parametrize("ahead", [None, 10])
def test_can_sell_knows_that_schwabs_clock_would_refuse_every_sale(desk, ahead):
    """R2: at once on the page, and in the bar of every LIVE page when it lasts."""
    desk.bought()
    desk.broker.ahead = ahead
    words, bar = "Automation cannot sell 8 SPY: ", lambda: str(desk.http.ok("get", "/execution")["automation"])
    later(desk, 1, 600.0)
    view = desk.view()
    assert view["can_sell"] is False and view["sentence"].endswith("Still manages 8 SPY but cannot sell it now.") and view["lot"]["protected"]
    assert [row["level"] for row in view["alerts"] if row["text"].startswith(words)] == ["warning"] and words not in bar()
    later(desk, 21, 600.0)
    assert [row["level"] for row in desk.view()["alerts"] if row["text"].startswith(words)] == ["danger"] and words in bar()
    desk.broker.ahead = 0
    later(desk, 1, 600.0)
    assert desk.view()["can_sell"] is True and desk.view()["sentence"] == "Managing 8 SPY." and words not in desk.alerts()


def test_can_sell_is_false_while_a_due_sale_is_refused(desk):
    """The page never says that automation can sell next to a message that it could not."""
    desk.bought()
    desk.rise()
    desk.clock.advance(5)
    desk.trade(605)
    desk.broker.quotes["SPY"]["quoteTime"] = desk.clock.ms(300)
    desk.step()
    assert "should be sold now" in desk.alerts() and desk.view()["can_sell"] is False
    desk.step(6)
    assert desk.view()["can_sell"] is False
    desk.clock.advance(31)
    desk.trade(619)
    desk.step(6)
    assert desk.view()["can_sell"] is True and "should be sold now" not in desk.alerts()


def last_call(desk, cancel=None):
    """Two seconds before automation gives up, its stop is cancelled for the sale."""
    desk.bought()
    if cancel:
        desk.broker.cancel = cancel
    desk.clock.set(datetime(2026, 12, 23, 20, 57, 58, tzinfo=UTC))
    desk.trade(600.0)
    desk.step()
    assert desk.lot("state") == "closing" and desk.listed("MARKET") == []


RESTS = "could not sell it before the close. A stop for 8 shares rests at Schwab at $"


def test_a_position_gets_its_stop_back_before_it_is_handed_over(desk):
    """L-a: two minutes before the close the sale is over, but not the protection."""
    last_call(desk)
    desk.clock.advance(3)
    desk.trade(600.0)
    desk.step()
    assert stops(desk) == [("CANCELED", 8), ("WORKING", 8)] and desk.listed("MARKET") == []
    desk.step(1)
    assert desk.lot("state") == "handed_over" and RESTS in desk.alerts() and desk.listed("MARKET") == []


def test_the_hand_over_waits_for_the_answer_to_a_cancel(desk):
    """L-a: the cancel is under way when automation gives up. It ends a moment later, and the stop comes back first."""
    last_call(desk, lambda key: httpx.Response(200))
    desk.step(3)
    assert desk.lot("state") == "closing" and stops(desk) == [("WORKING", 8)]
    desk.listed("STOP")[0].update(status="CANCELED", remainingQuantity=0)
    desk.trade(600.0)
    desk.step(6)
    desk.step(1)
    assert stops(desk) == [("CANCELED", 8), ("WORKING", 8)] and desk.lot("state") == "handed_over" and RESTS in desk.alerts()


def test_a_position_that_gets_no_stop_back_is_handed_over_without_one(desk):
    last_call(desk)
    desk.refuse("STOP")
    desk.clock.advance(3)
    desk.trade(600.0)
    desk.step()
    assert desk.lot("state") == "handed_over" and "Nothing protects the 8 shares at Schwab." in desk.alerts()


def test_a_refused_sale_keeps_how_high_the_price_was(desk):
    """The minute that raised the trail and the price that ends the trade arrive in one pass, and Schwab refuses the sale."""
    desk.bought()
    desk.trade(620)
    desk.clock.advance(60)
    desk.trade(605)
    desk.refuse("MARKET")
    desk.step()
    desk.step(1, 2)
    assert desk.lot("state") == "open" and [row["status"] for row in desk.listed("STOP")] == ["CANCELED", "WORKING"]
    assert json.loads(desk.lot("exit_state"))["state"]["high_water"] >= 620


def test_a_disconnect_that_fails_hands_nothing_over(desk):
    """L3: one transaction."""
    desk.bought()
    change(desk, "UPDATE broker_bindings SET connected_at=NULL, disconnected_at='x'")
    assert desk.http.call("post", "/brokers/schwab/disconnect", hand_over="hand over spy").status_code == 409
    assert desk.lot("state") == "open"


def test_market_data_reserves_requests_while_live_execution_is_unlocked(desk):
    kept = lambda: (desk.engine and desk.step(), schwab.get_client().limiter.kept)[1]
    assert kept() == schwab.RATE_RESERVE
    desk.create()
    assert kept() == schwab.RATE_RESERVE
    desk.arm()
    assert kept() == schwab.RATE_RESERVE
    desk.http.ok("post", f"/automation/runs/{desk.run}/disarm")
    assert kept() == schwab.RATE_RESERVE
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step(1, 2)
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
    assert desk.lot("state") == "open" and kept() == schwab.RATE_RESERVE
    desk.http.ok("post", f"/automation/lots/{desk.lot('id')}/settle", typed="hand over spy")
    assert kept() == schwab.RATE_RESERVE


# ------------------------------------------------------------------------------- losses

def lose(desk):
    desk.clock.advance(1)
    desk.trade(590)
    desk.fills(desk.listed("STOP")[-1], price=590)
    desk.step(6)
    desk.trade(600)


def test_the_loss_limit_of_the_run_ends_its_day(desk):
    desk.create(loss_pct="0.05")
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step(passes=2)
    desk.hold(8)
    desk.last = 590
    desk.hold(8)
    desk.step(6)
    assert "loss limit of the run is reached" in desk.alerts() and desk.lot("state") == "open"       # nothing is sold for it


def test_losses_in_a_row_pause_the_run(desk):
    desk.create(max_losing=1)
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step(passes=2)
    lose(desk)
    assert desk.lot("realized") == "-80.16" and desk.view()["reason"] == "1 losing trades in a row."
    desk.http.ok("post", f"/automation/runs/{desk.run}/resume")
    assert desk.view()["state"] == "running" and not desk.view()["armed"]


def test_a_stopped_run_stays_stopped_when_its_last_loss_arrives(desk, monkeypatch):
    """F4: the owner clicks Stop while Schwab is being read."""
    desk.create(max_losing=1)
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step(passes=2)
    real = live.engine_read

    async def read(path, account):
        desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
        return await real(path, account)
    monkeypatch.setattr(live, "engine_read", read)
    lose(desk)
    assert desk.lot("state") == "closed" and rows(desk.db, "SELECT state FROM live_automation_runs") == [("stopped",)]


def test_a_result_nobody_knows_ends_the_day_and_not_the_losing_streak(desk):
    """F11: a loss, then a position that was handed over, and a loss on the next day."""
    desk.create(max_losing=2)
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step(passes=2)
    lose(desk)
    assert desk.view()["today"]["realized"] == "-80.16"
    copy(desk, "live_automation_lots", desk.lot("id"), id="ll_" + "c" * 32, realized=None, candle="another")
    today = desk.view()["today"]
    assert today["realized"] is None and "did not state the price of a sale of SPY" in today["stopped"]
    desk.arm()
    desk.candle(603)
    desk.candle(603)
    desk.step()
    with pytest.raises(auto.Refused, match="is not known"), auto._reading(desk.db) as db:
        auto._may_enter(db, db.execute("SELECT * FROM live_automation_runs").fetchone(), "SPY", desk.clock.now())
    desk.jump(24, 15, 0)
    desk.trade(600.0)
    desk.arm()
    desk.seed()
    desk.candle()
    desk.step(passes=2)
    lose(desk)
    assert desk.view()["reason"] == "2 losing trades in a row."


def test_after_an_exit_the_ticker_waits(desk):
    desk.bought()
    lose(desk)
    desk.candle()
    desk.step()
    assert "Re-entry waits" in desk.jobs()[-1][1]


# ------------------------------------------------------------------------------- restarts and two backends

def restart(desk):
    live.recover(desk.db)
    auto.recover(desk.db)
    for memory in (live._sales, live._looked, live._order_ids):
        memory.clear()
    desk.engine = auto.Engine(desk.db)


class Crash(BaseException):
    """The process ends."""


def crash_after(patch, writes):
    """Right after this many saved transactions, of the engine and the gateway together."""
    count, real = [0], live.transaction

    @contextmanager
    def counted(path):
        with real(path) as db:
            yield db
        count[0] += 1
        if count[0] == writes:
            raise Crash
    patch.setattr(live, "transaction", counted)
    patch.setattr(auto, "transaction", counted)
    return count


@pytest.mark.parametrize("phase, writes", [*(("buy", n) for n in range(1, 20)), *(("sell", n) for n in range(1, 13))])
def test_a_crash_after_any_write_ends_flat_without_a_second_order(desk, monkeypatch, phase, writes):
    """A new process goes on from what was saved. Where Schwab's answer to an order was lost with the old one, it waits."""
    if phase == "buy":
        desk.armed().candle()
    else:
        desk.bought()
        desk.rise()
        desk.clock.advance(5)
        desk.trade(605)
    with monkeypatch.context() as patch:
        count = crash_after(patch, writes)
        with pytest.raises(Crash):
            desk.step(1, 5)
    restart(desk)
    price = 600.0 if phase == "buy" else 605
    for _ in range(12):
        desk.trade(price)
        desk.step(6)
    kinds = [body["orderType"] for body in desk.broker.placed()]
    assert kinds.count("LIMIT") <= 1 and kinds.count("MARKET") <= 1 and sum(row["status"] == "WORKING" for row in desk.listed("STOP")) <= 1
    if "answer to an order was lost: stop" in desk.alerts():       # claimed and never left, as far as anyone knows
        assert desk.lot("state") == "open" and "STOP" not in kinds
        desk.step(60)
        assert "Not protected at Schwab: 8 SPY has no working stop" in desk.alerts()
        return
    if phase == "buy" and desk.held():          # managed and protected again, then sold before the close
        assert desk.lot("state") == "open" and sum(row["status"] == "WORKING" for row in desk.listed("STOP")) == 1, desk.view()["alerts"]
        desk.clock.set(datetime(2026, 12, 23, 20, 45, 1, tzinfo=UTC))
        for _ in range(4):
            desk.trade(price)
            desk.step(6)
    if desk.lot("state") == "opening":          # it was claimed and never left: only the owner knows
        assert not desk.held() and "answer to an order was lost: buy" in desk.alerts()
    elif desk.lot("state") == "closing":
        assert "answer to an order was lost: sale" in desk.alerts() and kinds.count("MARKET") == 0
    else:
        assert desk.lot("state") in ([], "closed") and desk.held() == 0


def test_a_crash_between_a_claim_and_its_note_is_no_older_database(desk, monkeypatch):
    """The file has the order before it. The database is newer, so nothing is pulled, and the buy counts as unknown."""
    desk.armed()
    desk.http.send(dict(side="buy", instrument="AAPL", quantity=1, limit_price="190.10"))
    desk.candle()

    def crash(path):
        raise Crash
    with monkeypatch.context() as patch:
        patch.setattr(live, "_note_ledger", crash)
        with pytest.raises(Crash):
            desk.step()
    placed = len(desk.broker.placed())
    restart(desk)
    assert rows(desk.db, "SELECT killed FROM live_execution_state WHERE scope='global'") == [(0,)]
    assert rows(desk.db, "SELECT state FROM live_order_intents WHERE instrument='SPY'") == [("unknown",)] and placed == 1


def test_after_a_restart_a_lot_waits_for_a_clean_read(desk):
    desk.bought()
    restart(desk)
    assert not desk.view()["armed"]
    desk.broker.broken.add("/trader/v1/accounts/accountNumbers")
    orders, desk.broker.orders = desk.broker.orders, None
    desk.clock.advance(5)
    desk.trade(580)
    desk.step(6)
    assert "Waiting for a complete read" in desk.alerts() and len(desk.broker.writes) == 2
    desk.broker.orders = orders
    desk.broker.broken.clear()
    live.get_service().reset("schwab")          # the reader's own pause after a failure runs on a real clock
    desk.clock.advance(60)
    desk.trade(580)
    desk.step(6)
    desk.step(11)
    desk.step(1, 2)
    closed(desk, "stop_loss", "-160.16")


def test_only_one_backend_runs_the_engine(desk, monkeypatch):
    desk.bought()
    with monkeypatch.context() as patch:
        patch.setattr(live, "HOLDER", "another process")
        reads = len(desk.broker.reads)
        desk.step(6, 2)
        assert len(desk.broker.reads) == reads and "Live automation is not running" in desk.alerts()
        desk.clock.advance(31)          # the first one is gone
        desk.step()
        assert len(desk.broker.reads) > reads
    with pytest.raises(live.HTTPException) as refused:
        asyncio.run(live.submit_for_run(desk.db, desk.run, "exit", desk.lot("id"), live.ticket(
            "sell", "SPY", 8, "market", None, None, "day", "normal", None)))
    assert [lock["id"] for lock in refused.value.detail["locks"]] == ["lease"]


# ------------------------------------------------------------------------------- what may import what

def imported(path):
    """Every module name this file imports, anywhere in it."""
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[-1] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {(node.module or "").split(".")[-1], *(alias.name for alias in node.names)}
    return names


def test_paper_and_live_automation_do_not_know_each_other():
    folder = Path(auto.__file__).parent
    paper = [path for pattern in ("paper*.py", "automation_engine.py", "standing*.py", "run_*.py", "venues.py", "scanner*.py", "quick_scanner.py",
                                  "replay*.py", "signal_core.py", "bar_reads.py") for path in folder.glob(pattern)]
    assert len(paper) >= 10
    for path in paper:
        assert not {"live_automation", "live_execution", "live_automation_routes"} & imported(path), path.name
    for name in ("live_automation.py", "live_automation_routes.py"):
        assert not {"news_watch", "ai_router", "news", "paper_automation", "automation_engine", "schwab_orders", "webull_orders", "openai"} & imported(
            folder / name), name


def test_a_paper_run_never_reaches_the_gateway_with_every_lock_open(monkeypatch):
    """O5: a run of the real paper engine, from its candles through its orders to its exits, on a ledger of its own."""
    def touched(*args, **options):
        reached.append(args)
        raise AssertionError("PAPER reached live trading")
    reached = []
    for lock in ("LIVE_EXECUTION_ACTIVATION_ALLOWED", "LIVE_AUTOMATION_ACTIVATION_ALLOWED"):
        monkeypatch.setattr(live, lock, True)
    set_env()
    for module, names in ((live, ("submit_for_run", "cancel_for_run", "engine_read", "prepare", "confirm", "take_lease", "transaction", "_transport",
                                  "_facts", "_send")),
                          (auto, ("Engine", "transaction", "_reading", "_quote")),
                          (schwab_orders.SchwabOrders, ("_send",)), (webull_orders.WebullOrders, ("place", "cancel"))):
        for name in names:
            monkeypatch.setattr(module, name, touched)
    scenario = replay_soak.build_scenario("chop", 3, "AAPL", "scalp")
    cut = scenario.start_at + timedelta(minutes=60)
    result = replay_soak.run_replay(replace(scenario, bars=tuple(bar for bar in scenario.bars if bar.time < cut), end_at=cut + timedelta(minutes=2),
                                            restarts=()))
    assert result.stats["entries"] and result.stats["exits"] and result.stats["surfaced_errors"] == 0 and reached == []


def test_the_engine_starts_with_the_backend_after_the_recovery():
    text = Path(main.__file__).read_text(encoding="utf-8")
    assert text.index("live_execution.recover, database") < text.index("live_automation.recover, database") < text.index("live_automation.Engine(database)")
