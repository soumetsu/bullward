"""Prompt 94 regressions through the signed-in LIVE routes and mocked Schwab HTTP."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
import sqlite3
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from backend import live_automation as auto, live_execution as live, main, schwab
from backend.tests.fake_schwab import ACCOUNT, CALL, TODAY, contract, order, stock
from backend.tests.test_live_automation import change, desk, evidence, locked  # noqa: F401
from backend.tests.test_live_execution import (  # noqa: F401
    BUY, LIMITS, SELL, STOP, Http, broker, clock, db, failed, http, linked, rows, unlock,
)


def modify(http, ref, status=200, **fields):
    return http.ok("post", f"/accounts/{{a}}/orders/{ref}/modify/prepare", status,
                   **{"quantity": 5, "order_type": "limit", "limit_price": "190.00", **fields})


def puts(broker):
    return [(path, body) for method, path, body in broker.writes if method == "PUT"]


def ref_for(http, symbol="AAPL"):
    return next(row["ref"] for row in http.orders()["open"] if row["symbol"] == symbol)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_modify_excludes_the_original_reservation_and_sends_the_remaining_quantity(http, broker, side):
    broker.positions = [stock(quantity=5, value=950)]
    http.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "max_open_orders": 1, "max_position_pct": "2"})
    http.ok("post", "/accounts/{a}/execution/activate", typed="ACTIVATE LIVE TRADING 4321")
    http.ok("post", "/accounts/{a}/execution/rearm", typed="RE-ARM")
    old = broker.rest(order(side, quantity=8), **broker.fill(3, 190, broker.clock.text(150)))
    broker.order(old).update(status="WORKING", remainingQuantity=5)
    ref = ref_for(http)
    broker.clock.advance(live.POSITIONS_LAG.total_seconds() + 1)
    if side == "BUY":
        broker.current["buyingPower"] = 50
    review = modify(http, ref)
    assert review["can_confirm"] and review["replaces_ref"] == ref, review["gates"]
    assert review["order"]["side"] == side.lower() and review["order"]["quantity"] == 5
    sent = http.confirm(review)
    assert sent["state"] == "accepted" and sent["broker_ref"] != ref
    (path, payload), = puts(broker)
    assert path.endswith(f"/orders/{old}") and payload["orderLegCollection"][0]["quantity"] == 5
    assert payload["session"] == "NORMAL"
    assert http.confirm(review)["id"] == sent["id"] and len(puts(broker)) == 1


@pytest.mark.parametrize("changed", ["filled", "partially filled", "locked", "wrong consent"])
def test_modify_rechecks_the_target_and_consent_at_confirm(http, broker, monkeypatch, changed):
    old = broker.rest(order(quantity=12))
    review = modify(http, ref_for(http), quantity=12)
    assert review["confirm_text"]
    http.confirm(review, 422, typed="wrong")
    if changed == "filled":
        broker.order(old).update(broker.fill(12))
    elif changed == "partially filled":
        broker.order(old).update({**broker.fill(1), "remainingQuantity": 11, "status": "WORKING"})
    elif changed == "locked":
        unlock(monkeypatch, code=False)
    http.confirm(review, 423 if changed == "locked" else 409,
                 **({"consent": "1" * 64} if changed == "wrong consent" else {}))
    assert puts(broker) == []


def test_modify_refuses_multileg_orders_and_strict_body(http, broker):
    ticket = order()
    ticket["orderLegCollection"] += order("SELL", symbol="MSFT")["orderLegCollection"]
    broker.orders.append({"orderId": 12, "enteredTime": broker.clock.text(), "status": "WORKING", **ticket})
    ref = http.orders()["open"][0]["ref"]
    modify(http, ref, 422, side="sell")
    modify(http, ref, 409)


def test_a_lost_replacement_never_resends_or_matches_the_old_order(http, broker):
    broker.rest(order(quantity=5, price="190.00"))
    ref = ref_for(http)
    broker.replace = lambda reference, body: httpx.ReadTimeout("mock lost response")
    review = modify(http, ref)
    sent = http.confirm(review)
    assert sent["state"] == "unknown"
    assert http.confirm(review)["state"] == "unknown"
    found, = http.ok("get", "/accounts/{a}/reconcile")["unknown"]
    assert found["candidates"] == []
    next_review = modify(http, ref)
    assert not next_review["can_confirm"] and "unknown_orders" in failed(next_review)
    assert len(puts(broker)) == 1


def test_modify_a_managed_stop_requires_handover(desk):
    desk.bought()
    ref = ref_for(desk.http, "SPY")
    change = dict(quantity=8, order_type="stop", stop_price="590", limit_price=None, time_in_force="gtc")
    assert "HAND OVER SPY" in str(modify(desk.http, ref, 409, **change))
    review = modify(desk.http, ref, hand_over="HAND OVER SPY", **change)
    assert desk.lot("state") == "handed_over" and review["can_confirm"]
    assert desk.http.confirm(review)["state"] == "accepted"


@pytest.mark.parametrize("outside", [False, True])
def test_the_first_partial_fill_is_protected_before_positions_catch_up(desk, outside):
    desk.broker.place = lambda body: desk.market(body) if body["orderType"] == "STOP" else desk.broker.accept(body)
    desk.armed().candle()
    desk.step()
    desk.fills(desk.listed("LIMIT")[0], 3)
    desk.hold(0)
    if outside:
        desk.broker.rest(order("SELL", "SPY", 1, price="900.00"))
    desk.step(6)
    assert desk.lot("bought") == 3
    assert [row["quantity"] for row in desk.listed("STOP")] == ([] if outside else [3])


def test_two_complete_zero_match_reads_release_a_lost_protective_stop(desk):
    desk.broker.place = lambda body: httpx.ReadTimeout("mock") if body["orderType"] == "STOP" else desk.market(body)
    desk.armed().candle()
    desk.step(passes=2)
    desk.step(6)
    intent, = [row[0] for row in rows(desk.db, "SELECT id FROM live_order_intents WHERE state='unknown'")]
    desk.clock.advance(live.MATCH_WINDOW.total_seconds() + 1)
    desk.http.orders()
    assert desk.http.saved(intent) == "unknown"
    assert "cannot sell while the protective sell's outcome is unknown" in desk.alerts()
    desk.broker.place = desk.market
    desk.trade(600)
    desk.step(6)
    assert desk.http.saved(intent) == "rejected" and len(desk.listed("STOP")) == 1


def test_an_incomplete_order_list_interrupts_the_unknown_exit_proof(http, broker, clock, monkeypatch):
    broker.place = lambda body: httpx.ReadTimeout("mock")
    sent = http.send(STOP)
    clock.advance(live.MATCH_WINDOW.total_seconds() + 1)
    http.orders()
    read = live._snapshot

    async def incomplete(account, owner=True):
        return replace(await read(account, owner), orders_complete=False)

    with monkeypatch.context() as patch:
        patch.setattr(live, "_snapshot", incomplete)
        assert http.state(sent["id"]) == "unknown"
    assert http.state(sent["id"]) == "unknown"
    assert http.state(sent["id"]) == "unknown"
    clock.advance(live.MISSING_EXIT_READ_GAP.total_seconds())
    assert http.state(sent["id"]) == "rejected"


def test_a_newly_filled_lot_warns_after_fifteen_seconds_without_protection(desk):
    desk.broker.place = lambda body: httpx.ReadTimeout("mock") if body["orderType"] == "STOP" else desk.market(body)
    desk.armed().candle()
    desk.step(passes=2)
    assert desk.lot("bought") == 8
    desk.clock.advance(14)
    assert "Not protected at Schwab: 8 SPY" not in desk.alerts()
    desk.clock.advance(2)
    assert "Not protected at Schwab: 8 SPY" in desk.alerts()


@pytest.mark.parametrize("action", ["kill", "deactivate", "code", "setting"])
def test_a_gate_closed_while_resolving_a_write_token_prevents_dispatch(http, broker, monkeypatch, action):
    review = http.prepare()
    changes = {
        "kill": lambda: http.ok("post", "/execution/kill"),
        "deactivate": lambda: http.ok("post", "/accounts/{a}/execution/deactivate"),
        "code": lambda: unlock(monkeypatch, code=False),
        "setting": lambda: unlock(monkeypatch, setting=False),
    }
    during_write_token(monkeypatch, changes[action])
    assert http.confirm(review)["state"] == "rejected" and broker.placed() == []


def during_write_token(monkeypatch, action):
    original, client = live._transport, schwab.get_client()

    async def token():
        await asyncio.to_thread(action)
        return await client.access_token()

    def transport(account):
        writer = original(account)
        writer._client = type("Client", (), {"limiter": client.limiter, "access_token": staticmethod(token)})()
        return writer

    monkeypatch.setattr(live, "_transport", transport)


@pytest.mark.parametrize("action", ["pause", "age"])
def test_automation_entry_token_wait_rechecks_run_state_and_signal(desk, monkeypatch, action):
    desk.armed().candle()
    update = (lambda: desk.http.ok("post", f"/automation/runs/{desk.run}/pause")) if action == "pause" else (
        lambda: desk.clock.advance(live.SIGNAL_AGE.total_seconds() + 1))
    during_write_token(monkeypatch, update)
    desk.step()
    assert desk.broker.placed() == []
    state, = rows(desk.db, "SELECT state FROM live_order_intents")
    assert state == ("rejected",)


def test_liquidation_keeps_stops_for_skipped_instruments_and_reports_cancel_errors(http, broker, monkeypatch):
    broker.positions += [stock("NVDA", 0.5, 90)]
    skipped = broker.rest(order("SELL", "NVDA", quantity=1, kind="STOP", price=None, stop="80"))
    review = http.ok("post", "/accounts/{a}/liquidate/prepare")
    cancel = live._cancel_orders

    async def fail_first(path, account, **kwargs):
        if kwargs.get("role") == "entry":
            raise sqlite3.OperationalError("mock cancel failure")
        return await cancel(path, account, **kwargs)

    monkeypatch.setattr(live, "_cancel_orders", fail_first)
    result = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=review["batch"], typed=review["confirm_text"])
    assert result["problem"] and result["orders"][0]["state"] == "working"
    assert broker.order(skipped)["status"] == "WORKING"


def test_liquidation_reports_a_refused_sale_in_problem(http, broker):
    broker.place = lambda body: httpx.Response(400)
    review = http.ok("post", "/accounts/{a}/liquidate/prepare")
    result = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=review["batch"], typed=review["confirm_text"])
    assert result["orders"][0]["state"] == "rejected" and "market sale for AAPL was refused" in result["problem"]


def test_liquidation_warning_persists_until_the_full_fill(desk):
    desk.bought()
    desk.broker.place = desk.broker.accept
    plan = desk.http.ok("post", "/accounts/{a}/liquidate/prepare")
    desk.http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert desk.lot("left_behind")
    sale = next(row for row in desk.listed("MARKET") if row["orderLegCollection"][0]["instrument"]["symbol"] == "SPY")
    desk.fills(sale, 3)
    desk.http.orders()
    assert desk.lot("left_behind")
    sale.update(desk.broker.fill(8, 599, desk.clock.text()))
    desk.http.orders()
    assert desk.lot("left_behind") is None


def test_recent_filled_buys_charge_power_and_exposure_during_snapshot_lag(http, broker, clock):
    broker.positions = []
    broker.current["buyingPower"] = 1100
    broker.rest(order(quantity=2, price="190"), **broker.fill(2, 190, clock.text()))
    assert failed(http.prepare()) == {"buying_power"}
    broker.current["buyingPower"] = 50000
    http.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "max_position_pct": "1.2"})
    assert failed(http.prepare()) == {"position_size"}
    clock.advance(live.POSITIONS_LAG.total_seconds() + 5)
    assert not failed(http.prepare())


def test_manual_market_buy_is_a_limit_at_the_lowest_cap(http, broker):
    broker.current["buyingPower"] = 952.55
    review = http.prepare(order_type="market", limit_price=None)
    assert review["can_confirm"] and review["order"]["order_type"] == "limit" and review["order"]["limit_price"] == "190.51"
    assert any("$190.51" in message for message in review["warnings"])
    assert http.confirm(review)["state"] == "accepted"
    placed, = broker.placed()
    assert (placed["orderType"], placed["price"]) == ("LIMIT", "190.51")
    assert "limit" in http.refused("post", "/accounts/{a}/orders/prepare", 422, **{**BUY, "instrument": CALL,
                                      "order_type": "market", "limit_price": None})


def test_halt_all_cannot_be_downgraded_and_only_the_owner_can_release(http, db):
    outsider = Http(db, "another@example.test")
    outsider.ok("post", "/execution/kill", mode="halt_all")
    assert "already active" in http.refused("post", "/execution/kill", 409, mode="kill_new_risk")
    outsider.refused("post", "/execution/rearm", 403, typed="RE-ARM")
    released = http.ok("post", "/execution/rearm", typed="RE-ARM")
    assert "automation" in released and released["accounts"][0]["rearm_needed"]
    assert http.ok("post", "/execution/kill", mode="kill_new_risk")["status"]["kill"]["mode"] == "kill_new_risk"


def test_stale_quotes_of_held_lots_are_danger_alerts_in_regular_hours(desk):
    desk.bought()
    desk.clock.advance(70)
    alerts = desk.http.ok("get", "/execution")["automation"]["alerts"]
    assert any("latest stored quote for SPY is stale" in row["text"] for row in alerts)
    desk.trade(600)
    assert "latest stored quote" not in desk.alerts()


def test_poll_order_quotes_recovers_from_one_failed_pass(monkeypatch, tmp_path, caplog):
    calls = []
    state = SimpleNamespace(feed=SimpleNamespace(db_path=tmp_path / "poll.sqlite3"), chart_feeds={}, order_views={})

    def watched(path):
        calls.append(path)
        if len(calls) == 1:
            raise sqlite3.OperationalError("mock poll failure")
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "watched_symbols", watched)
    monkeypatch.setattr(main, "ORDER_QUOTE_POLL_SECONDS", 0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main.poll_order_quotes(SimpleNamespace(state=state)))
    assert calls == [state.feed.db_path] * 2 and "Order quote polling failed" in caplog.text


@pytest.mark.parametrize("first", [httpx.ConnectError("mock"), httpx.Response(401), httpx.Response(429)])
def test_transient_cancel_refusals_retry_even_if_the_cancel_note_fails(http, broker, monkeypatch, first):
    sent = http.send()
    ref = sent["broker_ref"]
    attempted = []

    def cancel(reference):
        attempted.append(reference)
        return first if len(attempted) == 1 else broker.cancelled(reference)

    def fail(*args):
        raise sqlite3.OperationalError("mock event write failure")

    broker.cancel = cancel
    monkeypatch.setattr(live, "_note_cancel", fail)
    done = http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")
    assert len(attempted) == 2 and done["cancelled"][0]["ended"]


def test_daily_loss_cancels_buys_and_latches_through_recovery(http, broker, clock):
    first = http.send()
    broker.initial["liquidationValue"] = 104000
    assert failed(http.prepare()) == {"daily_loss"}
    assert http.saved(first["id"]) == "cancelled"
    state = json.loads(live._loss_latches(http.db).read_text())
    assert set(state) == {http.account} and set(state[http.account]) == {"session", "reason"}
    broker.initial["liquidationValue"] = 100000
    live.recover(http.db)
    assert failed(http.prepare()) == {"daily_loss"}
    assert live._daily_loss(http.db, "different-account", clock.now()) is None
    clock.advance(86400)
    assert "daily_loss" not in failed(http.prepare())


def test_daily_loss_monitor_checks_resting_manual_entries_without_an_order_page(http, broker):
    first = http.send()
    broker.initial["liquidationValue"] = 104000
    asyncio.run(live.watch_daily_loss(http.db))
    assert http.saved(first["id"]) == "cancelled" and live._loss_latches(http.db).exists()


def test_new_runs_inherit_account_day_totals(desk):
    desk.create()
    session = desk.clock.now().date().isoformat()
    change(desk, "INSERT INTO live_automation_days (run, session, entries, realized, stopped) VALUES (?, ?, 2, '-120.25', ?)",
           desk.run, session, "Stopped for this session")
    desk.http.ok("post", f"/automation/runs/{desk.run}/stop")
    desk.create()
    today = desk.view()["today"]
    assert (today["entries"], today["realized"], today["stopped"]) == (2, "-120.25", "Stopped for this session")


def test_terminal_cancel_preserves_state_when_a_late_fill_is_reported(http, broker):
    first = http.send()
    ref = first["broker_ref"]
    http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")
    own, = broker.orders
    own.update(broker.fill(5, 189.9, broker.clock.text()))
    http.orders()
    own.update(broker.fill(4, 189.5, broker.clock.text()))
    http.orders()
    assert rows(http.db, "SELECT state, filled_quantity, average_price FROM live_order_intents WHERE id=?", first["id"]) == [
        ("cancelled", "5", "189.9")]


def test_an_older_gtc_stop_is_visible_and_can_be_cancelled(http, broker, clock):
    stop = broker.rest(order("SELL", kind="STOP", price=None, stop="180", duration="GOOD_TILL_CANCEL"),
                       enteredTime=(clock.now() - timedelta(days=120)).isoformat())
    http.ok("post", "/brokers/schwab/refresh")
    ref = ref_for(http)
    assert http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")["cancelled"][0]["ended"]
    assert broker.order(stop)["status"] == "CANCELED"


def test_limit_edits_require_activation_for_entries_but_leave_exit_and_liquidation_open(http, broker):
    http.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "max_order_notional": "4000"})
    assert any(lock["id"] == "account" for lock in http.prepare(BUY)["locks"])
    assert http.send(SELL)["state"] == "accepted"
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert not plan["locks"] and done["orders"][0]["state"] == "working"


def test_option_multiplier_and_unstated_approval_are_visible_at_review(http, broker):
    fields = dict(instrument=CALL, quantity=1, limit_price="5.1")
    review = http.prepare(**fields)
    assert review["can_confirm"] and any("Options approval is unstated" in warning for warning in review["warnings"])
    broker.quotes[CALL]["multiplier"] = 10
    assert failed(http.prepare(**fields)) == {"option_multiplier"}


def test_late_average_price_rebases_the_software_exit_state(desk):
    desk.broker.place = lambda body: (desk.market(body) if body["orderType"] == "STOP" else
                                      desk.broker.accept(body, status="FILLED", filledQuantity=8, remainingQuantity=0))
    desk.armed().candle()
    desk.step(passes=2)
    assert desk.lot("average_price") is None
    desk.listed("LIMIT")[0].update(desk.broker.fill(8, 600.1, desk.clock.text()))
    desk.step(6)
    assert json.loads(desk.lot("exit_state"))["state"]["entry_price"] == 600.1


def test_cancels_work_after_startup_recovery_failure_while_new_orders_stay_locked(http, broker):
    sent = http.send()
    live._ready.clear()
    ref = sent["broker_ref"]
    done = http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")
    assert done["cancelled"][0]["ended"]
    assert {lock["id"] for lock in http.prepare(SELL)["locks"]} == {"recovery"}
    live.recover(http.db)
    assert not http.prepare(SELL)["locks"]


def test_lifespan_retries_live_recovery_after_the_first_failure(http, broker, monkeypatch):
    recover = live.recover
    sent = http.send()
    monkeypatch.setenv("INVEST_OBSERVATIONS_DB", str(http.db))

    async def scenario():
        finish, loop = asyncio.Event(), asyncio.get_running_loop()
        attempted = []

        def recover_once(path):
            attempted.append(path)
            if len(attempted) == 1:
                raise sqlite3.OperationalError("mock startup recovery failure")
            recover(path)
            loop.call_soon_threadsafe(finish.set)

        monkeypatch.setattr(live, "recover", recover_once)
        async with main.lifespan(main.app):
            ref = sent["broker_ref"]
            done = await asyncio.to_thread(http.ok, "post", f"/accounts/{{a}}/orders/{ref}/cancel")
            assert done["cancelled"][0]["ended"]
            assert {lock["id"] for lock in (await asyncio.to_thread(http.prepare, SELL))["locks"]} == {"recovery"}
            await asyncio.wait_for(finish.wait(), 8)
            assert not (await asyncio.to_thread(http.prepare, SELL))["locks"] and len(attempted) == 2

    asyncio.run(scenario())


def test_old_windows_are_cached_during_five_second_polls_and_liquidation_stays_within_budget(http, broker, clock):
    limiter = schwab.get_client().limiter
    assert limiter.limit == 120 and limiter.window == 60
    names = ("AAPL", "MSFT", "NVDA", "AMZN", "META", "SPY")
    broker.positions = [stock(name, 5, 950) for name in names]
    for name in names:
        broker.rest(order("SELL", name, kind="STOP", price=None, stop="180", duration="GOOD_TILL_CANCEL"),
                    enteredTime=(clock.now() - timedelta(days=120)).isoformat())
    http.ok("post", "/brokers/schwab/refresh")
    account = live._load(http.db, http.owner, http.account)
    before = broker.reads.count(ACCOUNT + "/orders")
    for _ in range(12):
        clock.advance(5)
        facts = asyncio.run(live.engine_read(http.db, account))
        assert facts.orders_complete and len(facts.orders) == len(names)
    assert broker.reads.count(ACCOUNT + "/orders") - before == 12
    broker.place = broker.filled
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert not done["problem"] and len(done["orders"]) == len(names)
    assert {item["state"] for item in done["orders"]} == {"filled"}
    assert limiter.remaining > 0


def test_refused_historical_window_keeps_recent_orders_visible_and_expires_on_refresh(http, broker):
    broker.rest(order())

    def reject_older(request):
        if request.url.path == ACCOUNT + "/orders":
            if broker.latest_order_window(request):
                broker.broken.discard(request.url.path)
            else:
                broker.broken.add(request.url.path)

    answer = broker.answer

    def fallback(request):
        response = answer(request)
        if request.url.path == ACCOUNT + "/orders" and response.status_code == 500:
            return httpx.Response(400)
        return response

    broker.hook, broker.answer = reject_older, fallback
    refresh = http.ok("post", "/brokers/schwab/refresh")
    assert "Only the recent 59 days" in refresh["message"]
    visible = http.orders()
    assert visible["read"] and not visible["complete"] and len(visible["open"]) == 1
    before = broker.reads.count(ACCOUNT + "/orders")
    http.orders()
    assert broker.reads.count(ACCOUNT + "/orders") - before == 1
    broker.hook, broker.answer = None, answer
    http.ok("post", "/brokers/schwab/refresh")
    assert http.orders()["complete"]


def test_unknown_entry_without_an_id_uses_only_the_regular_poll(desk):
    desk.broker.place = lambda body: httpx.ReadTimeout("mock")
    desk.armed().candle()
    desk.step()
    desk.step(24)
    before = desk.broker.reads.count(ACCOUNT + "/orders")
    desk.step(2, 10)
    assert desk.broker.reads.count(ACCOUNT + "/orders") - before == 3
    assert not any(method == "DELETE" for method, _, _ in desk.broker.writes)


def test_unsuccessful_automated_entry_cancel_respects_retry_interval(desk, monkeypatch):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    attempts = []

    async def refused(*args, **kwargs):
        attempts.append(kwargs["entry_facts"])
        return False

    monkeypatch.setattr(live, "cancel_for_run", refused)
    desk.step(21)
    desk.step(2, 10)
    assert len(attempts) == 1 and attempts[0].orders_complete
    desk.step(auto.CANCEL_AGAIN.total_seconds())
    assert len(attempts) == 2


@pytest.mark.parametrize("action", ["kill", "limits"])
@pytest.mark.parametrize("purpose", ["exit", "liquidation"])
def test_manual_sales_survive_entry_epoch_changes_during_token_wait(http, broker, monkeypatch, purpose, action):
    if purpose == "exit":
        review = http.prepare(SELL)
    else:
        review = http.ok("post", "/accounts/{a}/liquidate/prepare")
    change_epoch = (lambda: http.ok("post", "/execution/kill", mode="halt_all")) if action == "kill" else (
        lambda: http.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "max_open_orders": 9}))
    during_write_token(monkeypatch, change_epoch)
    if purpose == "exit":
        assert http.confirm(review)["state"] == "accepted"
    else:
        sold = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=review["batch"], typed=review["confirm_text"])
        assert sold["orders"][0]["state"] == "working"
    assert len(broker.placed()) == 1


@pytest.mark.parametrize("action", ["kill", "limits"])
def test_a_protective_stop_survives_entry_epoch_changes_during_token_wait(desk, monkeypatch, action):
    desk.armed().candle()
    desk.step()
    if action == "kill":
        change_epoch = lambda: desk.http.ok("post", "/execution/kill", mode="halt_all")
    else:
        def change_epoch():
            # Model a limit edit in the same connection while the lot is still managed.
            change(desk, "UPDATE live_risk_limits SET max_open_orders=9")
            change(desk, "UPDATE live_execution_state SET epoch=epoch+1, rearm_needed=1 WHERE account IS NOT NULL")
    during_write_token(monkeypatch, change_epoch)
    desk.step(6)
    assert len(desk.listed("STOP")) == 1


def test_daily_loss_only_cancels_addressable_orders_and_throttles_retries(http, broker, clock):
    broker.place = lambda body: httpx.ReadTimeout("mock")
    intent = http.send()
    broker.initial["liquidationValue"] = 104000
    for _ in range(3):
        http.orders()
    assert http.saved(intent["id"]) == "unknown"
    assert not any(method == "DELETE" for method, _, _ in broker.writes)

    broker.rest(order(quantity=3))
    broker.cancel = lambda reference: httpx.Response(500)
    http.orders()
    http.orders()
    assert sum(method == "DELETE" for method, _, _ in broker.writes) == 1
    clock.advance(live.LOSS_CANCEL_INTERVAL.total_seconds())
    http.orders()
    assert sum(method == "DELETE" for method, _, _ in broker.writes) == 2


def test_replacement_credit_cannot_spend_unsettled_cash(http, broker):
    broker.kind = "CASH"
    broker.current.update(cashBalance=1000, totalCash=1000, cashAvailableForTrading=1000,
                          cashAvailableForWithdrawal=1000, unsettledCash=500)
    broker.rest(order(quantity=5))
    review = modify(http, ref_for(http))
    assert failed(review) == {"settled_cash"} and puts(broker) == []


@pytest.mark.parametrize("group", ["oco", "multi-leg"])
def test_liquidation_plan_lists_a_holding_with_a_grouped_exit_as_skipped(http, broker, group):
    broker.positions += [stock("MSFT", 5, 1100)]
    sell = order("SELL", quantity=5)
    if group == "oco":
        top = dict(orderStrategyType="OCO", childOrderStrategies=[
            dict(sell, orderId=7802, enteredTime=broker.clock.text(), status="WORKING", quantity=5, filledQuantity=0),
            dict(sell, orderId=7803, enteredTime=broker.clock.text(), status="WORKING", quantity=5, filledQuantity=0)])
    else:
        top = {**sell, "orderLegCollection": [*sell["orderLegCollection"],
                                              *order("SELL_TO_CLOSE", CALL, quantity=1)["orderLegCollection"]]}
    broker.orders.append(dict(top, orderId=7801, enteredTime=broker.clock.text(), status="WORKING", quantity=5, filledQuantity=0))
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    assert [item["instrument"] for item in plan["positions"]] == ["MSFT"]
    assert plan["skipped"][0]["instrument"] == "AAPL" and "grouped or multi-leg" in plan["skipped"][0]["reason"]
    sold = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert sold["orders"][0]["state"] == "working" and sold["cancelled"] == []


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_a_fill_during_put_cancels_the_replacement_and_sets_a_danger_alert(http, broker, side):
    original = broker.rest(order(side, quantity=5))
    review = modify(http, ref_for(http))
    def replace_with_fill(old, body):
        broker.order(old).update(broker.fill(2, 190, broker.clock.text()))
        return broker.replaced(old, body)

    broker.replace = replace_with_fill
    result = http.confirm(review)
    assert result["state"] == "cancelled" and broker.order(original)["filledQuantity"] == 2
    assert len(puts(broker)) == 1 and sum(method == "DELETE" for method, _, _ in broker.writes) == 1
    assert any("filled further during replacement" in event["reason"] for event in result["events"])
    alerts = http.ok("get", "/execution")["automation"]["alerts"]
    assert any("filled further during replacement" in alert["text"] for alert in alerts)


@pytest.mark.parametrize("ambiguous", ["clock", "same-symbol sell"])
def test_an_unknown_exit_requires_sound_complete_reads_without_other_sells(http, broker, clock, ambiguous):
    broker.place = lambda body: httpx.ReadTimeout("mock")
    sent = http.send(STOP)
    if ambiguous == "same-symbol sell":
        broker.rest(order("SELL", quantity=1))
    else:
        broker.ahead = 25
    clock.advance(live.MATCH_WINDOW.total_seconds() + 1)
    assert http.state(sent["id"]) == "unknown"
    clock.advance(live.MISSING_EXIT_READ_GAP.total_seconds() + 1)
    assert http.state(sent["id"]) == "unknown"


@pytest.mark.parametrize("name, day, close", [(TODAY, 23, 21), ("SPY261224C00600000", 24, 18)])
def test_0dte_entry_expiry_gate_closes_at_the_session_end(http, broker, clock, name, day, close):
    broker.quotes[name] = dict(broker.quotes[TODAY])
    at = clock.now().replace(day=day, hour=close, minute=0, second=0, microsecond=0)
    fields = dict(instrument=name, quantity=1, limit_price="1.02")
    clock.set(at - timedelta(minutes=15))
    assert http.prepare(**fields)["can_confirm"]
    clock.set(at)
    review = http.prepare(**fields)
    assert {"expiry", "regular_hours"} <= failed(review)
    assert any("end of its trading session" in gate["message"] for gate in review["gates"] if gate["code"] == "expiry")


def test_a_filled_liquidation_for_fewer_shares_keeps_the_lot_warning(desk):
    desk.bought()
    desk.hold(5)
    plan = desk.http.ok("post", "/accounts/{a}/liquidate/prepare")
    assert next(item for item in plan["positions"] if item["instrument"] == "SPY")["quantity"] == 5
    sold = desk.http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert next(item for item in sold["orders"] if item["instrument"] == "SPY")["state"] == "filled"
    assert desk.lot("left_behind")


@pytest.mark.parametrize("mode", ["delayed_replaced", "check_read_fails"])
def test_moving_a_protective_stop_keeps_the_new_stop_when_old_read_is_slow_or_fails(http, broker, monkeypatch, mode):
    original = broker.rest(order("SELL", quantity=5, kind="STOP", price=None, stop="185.00", duration="GOOD_TILL_CANCEL"))
    review = modify(http, ref_for(http), order_type="stop", limit_price=None, stop_price="186.00", time_in_force="gtc")
    monkeypatch.setattr(live, "FOLLOW_SECONDS", 0)
    adapter = live.get_service().adapters["schwab"]
    real_reviewed = adapter.reviewed_order
    calls = {"n": 0}

    async def scripted_reviewed(fp, order_id, entered_at):
        calls["n"] += 1
        if mode == "check_read_fails":
            raise httpx.ReadTimeout("mock check read failure")
        row = await real_reviewed(fp, order_id, entered_at)
        if calls["n"] < 2 and row is not None:
            return replace(row, raw_status="WORKING", outcome="working")
        return row

    monkeypatch.setattr(adapter, "reviewed_order", scripted_reviewed)
    result = http.confirm(review)
    assert result["state"] == "accepted"
    assert sum(method == "DELETE" for method, _, _ in broker.writes) == 0
    if mode == "delayed_replaced":
        assert calls["n"] == 2
        assert not any("could not be verified" in event["reason"] for event in result["events"])
    else:
        assert calls["n"] == live.FOLLOW_READS
        assert any("could not be verified" in event["reason"] and "left open" in event["reason"]
                   for event in result["events"])


def test_proven_fill_during_stop_replacement_warns_remaining_shares_have_no_stop(http, broker):
    original = broker.rest(order("SELL", quantity=5, kind="STOP", price=None, stop="185.00", duration="GOOD_TILL_CANCEL"))
    review = modify(http, ref_for(http), order_type="stop", limit_price=None, stop_price="186.00", time_in_force="gtc")

    def replace_with_fill(old, body):
        broker.order(old).update(broker.fill(2, 185, broker.clock.text()))
        return broker.replaced(old, body)

    broker.replace = replace_with_fill
    result = http.confirm(review)
    assert result["state"] == "cancelled" and broker.order(original)["filledQuantity"] == 2
    assert any("Remaining shares have no stop at Schwab." in event["reason"] for event in result["events"])


def test_liquidation_cancels_an_opening_vertical_spread(http, broker):
    broker.positions = [stock("AAPL", 5, 950)]
    spread = {
        **order("BUY_TO_OPEN", CALL, quantity=1),
        "orderLegCollection": [
            *order("BUY_TO_OPEN", CALL, quantity=1)["orderLegCollection"],
            *order("SELL_TO_OPEN", "AAPL261231C00205000", quantity=1)["orderLegCollection"],
        ],
    }
    spread_id = broker.rest(spread)
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    assert [item["instrument"] for item in plan["positions"]] == ["AAPL"]
    assert plan["skipped"] == []
    assert len(plan["cancels"]) == 1
    sold = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert any(item["ended"] for item in sold["cancelled"])
    assert broker.order(spread_id)["status"] == "CANCELED"
    assert sold["orders"][0]["state"] == "working"


def test_end_buy_still_cancels_resting_entry_on_lost_track_lot_after_restart(desk):
    desk.broker.place = desk.broker.accept
    desk.armed().candle()
    desk.step()
    with live.transaction(desk.db) as db:
        lot = live.lot_of(db, desk.http.account)
        db.execute("UPDATE live_automation_lots SET state='lost_track' WHERE id=?", (lot["id"],))
    desk.engine.memory.clear()
    desk.step(auto.ENTRY_WAIT.total_seconds() + 1)
    assert any(method == "DELETE" for method, _, _ in desk.broker.writes)


def test_rate_reserve_covers_held_lot_polling_and_exit_under_market_data_saturation(http, broker, clock):
    limiter = schwab.get_client().limiter
    assert schwab.RATE_RESERVE >= 64 and limiter.limit == 120 and limiter.window == 60
    broker.positions = [stock("AAPL", 5, 950)]
    broker.rest(order("SELL", "AAPL", kind="STOP", price=None, stop="180", duration="GOOD_TILL_CANCEL"),
                enteredTime=(clock.now() - timedelta(days=120)).isoformat())
    # Warm the 5-minute historical order cache before the busy minute begins.
    http.ok("post", "/brokers/schwab/refresh")
    clock.advance(61)
    limiter.kept = schwab.RATE_RESERVE
    # Market data consumes every non-reserved request allowed in the minute.
    market_calls = 0
    while limiter.reserve(limiter.kept) == 0:
        market_calls += 1
    assert market_calls == schwab.RATE_LIMIT - schwab.RATE_RESERVE
    assert limiter.reserve(limiter.kept) > 0
    assert limiter.remaining == schwab.RATE_RESERVE
    # A full minute of 5-second held-lot engine reads (12 x 3 = 36 requests) plus a cancel/sell exit stays within budget.
    account = live._load(http.db, http.owner, http.account)
    for _ in range(12):
        facts = asyncio.run(live.engine_read(http.db, account))
        assert facts.orders_complete and len(facts.orders) == 1
    broker.place = broker.filled
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert not done["problem"] and done["orders"][0]["state"] == "filled"
    assert limiter.remaining >= 0
