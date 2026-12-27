"""Deterministic scanner sells require exclusive, current local ledger ownership."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from threading import Barrier
from uuid import uuid4

import pytest

from backend import option_chain, paper, paper_automation


def _setup(db, ownership):
    run = paper_automation.start_automation(db, paper_automation.AutomationStart(
        legacy_mode=True,
        symbol="AAPL", scanner=True,
    ))["run"]["id"]
    if ownership == "other_run":
        old_run = run
        run = paper_automation.start_automation(db, paper_automation.AutomationStart(
            legacy_mode=True,
            symbol="AAPL", scanner=True,
        ))["run"]["id"]
    else:
        old_run = run
    now = datetime.now(UTC)
    earlier = (now - timedelta(minutes=1)).isoformat()
    candle = now.isoformat()
    entry, sell, snapshot, target = (str(uuid4()) for _ in range(4))
    with paper.transaction(db) as c:
        observation = c.execute(
            """INSERT INTO observations(source,ticker,source_time_ms,received_at_utc,source_message_json)
               VALUES ('fixture','AAPL',?,?,'{}') RETURNING *""", (int(now.timestamp()*1000)+1000, candle),
        ).fetchone()
        order = paper.submit_order(c, "live", "AAPL", "buy", entry, 2, None)
        paper._fill(c, paper.position(c, "live", "AAPL"), order, observation, Decimal("100"))
        c.execute("""INSERT INTO paper_automation_jobs
            (id, run_id, book, symbol, interval, strategy, candle, cutoff, order_id, status)
            VALUES (?,?,'live','AAPL','1m',?,?,?,?,'filled')""",
                  (entry, old_run, paper_automation.STRATEGY_ID, earlier, earlier, order["id"]))
        if ownership != "manual":
            c.execute("""INSERT INTO automation_positions
                (id,run,book,symbol,code,instrument,venue,quantity,entry_price,exit_plan,entry_job,entry_order,
                 created_at,opened_at,status)
                VALUES (?,?,'live','AAPL','AAPL','stock','local',2,'100','{}',?,?,?,?,'open')""",
                      (target, old_run, entry, order["id"], earlier, earlier))
        facts = {"account": {"book": "live", "shares": 2}, "symbol": "AAPL", "interval": "1m",
                 "candle_timestamp": candle, "market_data": "recorded", "sma": {"crossover": "down"}}
        c.execute("INSERT INTO decision_snapshots VALUES (?,?)",
                  (snapshot, json.dumps({"facts": facts, "missing": []})))
        c.execute("""INSERT INTO paper_automation_jobs
             (id, run_id, book, symbol, interval, strategy, candle, cutoff, snapshot_id, status)
             VALUES (?,?,'live','AAPL','1m',?,?,?,?,'analyzing')""",
                  (sell, run, paper_automation.STRATEGY_ID, candle, candle, snapshot))
    return run, sell, observation


@pytest.mark.parametrize("ownership", ("manual", "other_run"))
def test_scanner_skips_unowned_stock(temp_db, ownership):
    run, job, _ = _setup(temp_db, ownership)
    paper_automation.apply_saved_decision(temp_db, run, job, None)
    with paper.transaction(temp_db) as c:
        assert c.execute("SELECT status FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()[0] == "no_order"
        assert not c.execute("SELECT 1 FROM paper_orders WHERE side='sell'").fetchone()


@pytest.mark.parametrize("position_changed", (False, True))
@pytest.mark.parametrize("frozen_authorization", (False, True))
def test_scanner_claims_one_exact_stock_and_rechecks_at_fill(temp_db, position_changed, frozen_authorization):
    run, job, observation = _setup(temp_db, "owned")
    if frozen_authorization:
        with paper.transaction(temp_db) as c:
            target = c.execute("SELECT id FROM automation_positions WHERE run=?", (run,)).fetchone()[0]
            snapshot = c.execute("SELECT snapshot_id FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()[0]
            c.execute("""UPDATE decision_snapshots SET snapshot_json=json_set(
                         snapshot_json, '$.facts.allowed_order', json(?)) WHERE id=?""",
                      (json.dumps(dict(action="sell", instrument="stock", code="AAPL", position_id=target,
                                       max_quantity=2)), snapshot))
    barrier = Barrier(2)

    def exit_position():
        barrier.wait(timeout=5)
        paper_automation.apply_saved_decision(temp_db, run, job, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = pool.submit(exit_position), pool.submit(exit_position)
        one.result(timeout=10)
        two.result(timeout=10)

    with paper.transaction(temp_db) as c:
        orders = c.execute("SELECT * FROM paper_orders WHERE side='sell'").fetchall()
        assert len(orders) == 1 and orders[0]["quantity"] == 2
        if position_changed:
            # The original lots are sold and two manual shares take their place. Equal aggregate size is insufficient.
            for side in ("sell", "buy"):
                manual = paper.submit_order(c, "live", "AAPL", side, str(uuid4()), 2, None)
                paper._fill(c, paper.position(c, "live", "AAPL"), manual, observation, Decimal("100"))
        paper._fill(c, paper.position(c, "live", "AAPL"), orders[0], observation, Decimal("100"))
        status = c.execute("SELECT status FROM paper_orders WHERE id=?", (orders[0]["id"],)).fetchone()[0]
        assert status == ("rejected" if position_changed else "filled")
        assert paper.position(c, "live", "AAPL")["shares"] == (2 if position_changed else 0)


@pytest.mark.parametrize("position_changed", (False, True))
def test_scanner_option_claim_checks_provenance_and_links_fill(temp_db, monkeypatch, position_changed):
    run, job_id, _ = _setup(temp_db, "owned")
    now = datetime.now(UTC)
    code = f"AAPL{now + timedelta(days=30):%y%m%d}C00100000"
    plan = {"code": code, "quantity": 2, "limit": "1.00"}
    with paper.transaction(temp_db) as c:
        target = c.execute("SELECT * FROM automation_positions WHERE run=?", (run,)).fetchone()
        entry = uuid4().hex
        c.execute("""UPDATE automation_positions SET instrument='option',code=?,entry_order=NULL,entry_ref=?
                     WHERE id=?""", (code, entry, target["id"]))
        c.execute("INSERT INTO contracts VALUES ('live',?,2,'200','1',?)", (code, now.isoformat()))
        c.execute("INSERT INTO tickets VALUES (?,'live',?,'BUY',2,'1','filled',?,?)",
                  (entry, code, now.isoformat(), target["entry_job"]))
        job = paper_automation._job(c, run, job_id)
        facts = {"symbol": "AAPL", "account": {"book": "live"}, "option_plan": plan,
                 "allowed_order": {"action": "sell", "instrument": "option", "code": code, "max_quantity": 2,
                                   "position_id": target["id"]}}
        routed = paper_automation._submit_scanner_exit(c, paper_automation._run(c, run), job, facts, "option",
                                                       plan, "Deterministic scanner exit", exact=target["id"])
        assert routed
        if position_changed:
            c.execute("INSERT INTO tickets VALUES (?,'live',?,'BUY',2,'1','filled',?,NULL)",
                      (uuid4().hex, code, now.isoformat()))
    spec = option_chain.contract(code)
    monkeypatch.setattr(option_chain, "listed", lambda *a, **kw: [spec])
    monkeypatch.setattr(option_chain, "quotes", lambda *a, **kw: {
        code: dict(spec, time=int(now.timestamp() * 1000), bid=1.0, ask=1.1),
    })
    paper_automation._route_saved_order(temp_db, run, job_id, routed, "Deterministic scanner exit")
    with paper.transaction(temp_db) as c:
        row = dict(c.execute("SELECT * FROM automation_positions WHERE id=?", (target["id"],)).fetchone())
        ticket = c.execute("SELECT id, status FROM tickets WHERE job=?", (job_id,)).fetchone()
        if position_changed:
            assert row["status"] == "open"
            assert ticket is None
            assert c.execute("SELECT qty FROM contracts WHERE book='live' AND code=?", (code,)).fetchone()[0] == 2
        else:
            assert row["status"] == "exiting"
            assert (row["exit_ref"], "filled") == tuple(ticket)
    if not position_changed:
        assert paper_automation._settle_exit(temp_db, row, now) == "closed"
