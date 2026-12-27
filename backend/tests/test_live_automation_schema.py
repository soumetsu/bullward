"""Schema v17: live automation (Prompt 87 F)."""
from contextlib import closing
import sqlite3
from unittest.mock import patch
from uuid import uuid4

import pytest

from backend import database
from backend.tests.test_live_execution_schema import NOW, account, db, insert, intent, key, refused, schema  # noqa: F401
from backend.workspace import DEFAULT_PROFILE_ID as PROFILE

DAY = "2026-12-23"


def run(db, key, **changes):
    row = {**dict(id="la_" + uuid4().hex, profile=PROFILE, account=key, settings="{}", settings_hash="a" * 64, since=NOW,
                  created_at=NOW, updated_at=NOW), **changes}
    insert(db, "live_automation_runs", **row)
    return row["id"]


def lot(db, key, owner, **changes):
    row = {**dict(id="ll_" + uuid4().hex, run=owner, account=key, symbol="SPY", interval="15m", candle=NOW, strategy="ema", params="{}",
                  evidence="1:x", ordered=5, stop_price="590", exit_profile="{}", exit_state="{}", session=DAY, created_at=NOW,
                  updated_at=NOW), **changes}
    insert(db, "live_automation_lots", **row)
    return row["id"]


def job(db, owner, candle=NOW, **changes):
    insert(db, "live_automation_jobs", **{**dict(run=owner, symbol="SPY", interval="15m", candle=candle, ended_at=NOW, mode="observe",
                                                 reason="x", created_at=NOW), **changes})
    return db.execute("SELECT last_insert_rowid()").fetchone()[0]


@pytest.mark.parametrize("version", [13, 16])
def test_an_upgrade_changes_only_the_expected_existing_schema_objects(tmp_path, version):
    fresh, path = tmp_path / "fresh.sqlite3", tmp_path / "old.sqlite3"
    database.migrate_database(fresh)
    with patch.object(database, "SCHEMA_VERSION", version):
        database.migrate_database(path)
    if version == 16:
        with closing(sqlite3.connect(path)) as connection, connection:
            old = account(connection)
            order = intent(connection, old)
            connection.execute("UPDATE live_execution_state SET killed=1, killed_at=?", (NOW,))
    before = schema(path)
    database.migrate_database(path)
    assert schema(path) == schema(fresh)
    changed = sorted(row[1] for row in before if row not in schema(path))
    assert version != 16 or changed == ["automation_positions", "automation_run_settings", "live_execution_state",
                                        "paper_orders", "strategy_scorecards"]
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT killed, epoch, kill_mode FROM live_execution_state").fetchall() == [
            (int(version == 16), 0, "halt_all")]
        assert version != 16 or connection.execute("SELECT id FROM live_order_intents").fetchall() == [(order,)]


def test_handed_over_positions_are_found_by_an_index(db):
    plan = db.execute("EXPLAIN QUERY PLAN SELECT * FROM live_automation_lots WHERE account=? AND state='handed_over' AND remaining>0", ("a",)).fetchall()
    assert any("live_automation_handed_over" in str(row[-1]) for row in map(tuple, plan))


def test_the_bars_database_gets_nothing(temp_bars_db):
    assert not [row for row in schema(temp_bars_db) if "live_automation" in row[1]]


def test_an_account_has_one_run_that_is_not_stopped(db, key):
    first = run(db, key)
    refused(run, db, key)
    db.execute("UPDATE live_automation_runs SET state='stopped' WHERE id=?", (first,))
    run(db, key)
    refused(db.execute, f"DELETE FROM live_automation_runs WHERE id='{first}'", match="kept")


@pytest.mark.parametrize("bad", [dict(mode="armed"), dict(armed_at=NOW), dict(id="lv_" + "a" * 32), dict(state="on"), dict(settings="{"),
                                 dict(mode="armed", armed_at=NOW, armed_until=NOW, armed_hash="a" * 64, state="paused")])
def test_an_arming_is_complete_and_only_of_a_running_run(db, key, bad):
    refused(run, db, key, **bad)
    run(db, key, mode="armed", armed_at=NOW, armed_until=NOW, armed_hash="a" * 64)


def test_a_candle_is_decided_once_and_an_order_has_its_plan(db, key):
    owner = run(db, key)
    first = job(db, owner)
    refused(job, db, owner)
    refused(db.execute, f"UPDATE live_automation_jobs SET outcome='ordered' WHERE id={first}")
    db.execute(f"UPDATE live_automation_jobs SET outcome='ordered', planned='{{}}', planned_risk='12.5' WHERE id={first}")
    refused(db.execute, f"DELETE FROM live_automation_jobs WHERE id={first}", match="kept")
    db.execute(f"DELETE FROM live_automation_jobs WHERE id={job(db, owner, 'later')}")


def test_one_unfinished_lot_for_a_run_and_for_a_ticker(db, key):
    owner = run(db, key)
    first = lot(db, key, owner)
    refused(lot, db, key, owner, symbol="QQQ")
    db.execute("UPDATE live_automation_runs SET state='stopped' WHERE id=?", (owner,))
    second = run(db, key)
    refused(lot, db, key, second)
    refused(db.execute, f"UPDATE live_automation_lots SET state='closed' WHERE id='{first}'")
    refused(db.execute, f"UPDATE live_automation_lots SET bought=6 WHERE id='{first}'")
    db.execute(f"UPDATE live_automation_lots SET state='closed', closed_at='{NOW}' WHERE id='{first}'")
    lot(db, key, second)


def test_an_order_belongs_to_a_lot_and_a_decision_has_one(db, key):
    owner = run(db, key)
    held, decision = lot(db, key, owner), job(db, owner)
    link = dict(run=owner, lot=held)
    refused(insert, db, "live_automation_orders", intent=intent(db, key), purpose="entry", **link)
    refused(insert, db, "live_automation_orders", intent=intent(db, key), purpose="exit", job=decision, **link)
    insert(db, "live_automation_orders", intent=intent(db, key), purpose="entry", job=decision, **link)
    refused(insert, db, "live_automation_orders", intent=intent(db, key), purpose="entry", job=decision, **link)


def test_events_never_change(db, key):
    insert(db, "live_automation_events", run=run(db, key), change="x", cause="x", at=NOW)
    refused(db.execute, "UPDATE live_automation_events SET cause='y'", match="never change")
    refused(db.execute, "DELETE FROM live_automation_events", match="kept")
