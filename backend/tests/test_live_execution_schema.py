"""Schema v16: LIVE order intents, events, switches and limits (Prompt 87 E-be)."""
from contextlib import closing
import sqlite3
from unittest.mock import patch
from uuid import uuid4

import pytest

from backend import database
from backend.workspace import DEFAULT_PROFILE_ID as PROFILE

NOW = "2026-12-23T15:00:00.000000+00:00"
TABLES = {"live_order_intents", "live_order_events", "live_execution_state", "live_risk_limits"}
SEND = dict(state="dispatching", dispatched_at=NOW)


@pytest.fixture
def db(temp_db):
    with closing(sqlite3.connect(temp_db, isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


def insert(db, table, **row):
    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))


def account(db, kind="broker", **changes):
    key = "lv_" + uuid4().hex
    broker = {**dict(provider="schwab", fingerprint=uuid4().hex * 2, mask="••1234", account_class="taxable", account_type="margin",
                     execution="locked"), **changes} if kind == "broker" else dict(provider="manual")
    insert(db, "live_accounts", id=key, kind=kind, profile=PROFILE, name="x", created_at=NOW, **broker)
    return key


@pytest.fixture
def key(db):
    return account(db)


def intent(db, key, **changes):
    row = {**dict(id=uuid4().hex, profile=PROFILE, account=key, generation=NOW, session="s", role="entry", instrument="AAPL",
                  asset_type="equity", side="buy", effect="open", quantity=5, order_type="limit", limit_price="190.00",
                  time_in_force="day", trading_session="normal", payload_hash="a" * 64, idempotency_key=uuid4().hex,
                  reserved_amount="950", consent_expires_at=NOW, created_at=NOW, updated_at=NOW), **changes}
    insert(db, "live_order_intents", **row)
    return row["id"]


EXIT = dict(role="exit", side="sell", effect="close", reserved_quantity=5, reserved_amount="0")


def change(db, key, **values):
    db.execute(f"UPDATE live_order_intents SET {', '.join(f'{name}=?' for name in values)} WHERE id=?", (*values.values(), key))


def refused(work, *args, match=None, **values):
    with pytest.raises(sqlite3.IntegrityError, match=match):
        work(*args, **values)


@pytest.mark.parametrize("bad", [
    dict(id="x"), dict(profile="nobody"), dict(account="lv_" + "0" * 32), dict(kind="manual"), dict(role="exit"),
    dict(side="sell"), dict(effect="close"), dict(side="sell", effect="open"), dict(quantity=0), dict(quantity=1.5),
    dict(quantity="5x"), dict(order_type="stop", limit_price=None, stop_price="1"), dict(limit_price=None), dict(limit_price="0"),
    dict(limit_price="1e3"), dict(limit_price="-1"), dict(stop_price="1"), dict(order_type="market"), dict(time_in_force="fok"),
    dict(trading_session="am"), dict(payload_hash="a"), dict(reserved_amount="-1"), dict(reserved_quantity=5),
    dict(instrument="aapl"), dict(asset_type="future"), {**EXIT, "reserved_quantity": 4}, dict(session=None), dict(generation=None)])
def test_an_intent_is_one_of_the_allowed_orders(db, key, bad):
    intent(db, key)
    intent(db, key, **EXIT)
    refused(intent, db, key, **bad)


def test_an_intent_belongs_to_a_broker_account(db):
    refused(intent, db, account(db, "manual"))


def test_an_order_starts_prepared_and_is_sent_once(db, key):
    for state in ("dispatching", "accepted", "filled"):
        refused(intent, db, key, state=state, dispatched_at=NOW, match="starts as prepared")
    refused(intent, db, key, broker_ref="a" * 64, match="starts as prepared")
    first = intent(db, key)
    refused(change, db, first, state="dispatching")                 # its time is part of it
    change(db, first, **SEND)
    change(db, first, state="unknown")
    refused(change, db, first, state="dispatching", match="at most once")
    change(db, first, state="filled", released_at=NOW)
    for state in ("working", "unknown", "cancelled"):
        refused(change, db, first, state=state, match="is over")


def test_one_order_of_an_account_is_on_its_way_at_a_time(db, key):
    first, second = intent(db, key), intent(db, key)
    change(db, first, **SEND)
    refused(change, db, second, **SEND)
    change(db, intent(db, account(db)), **SEND)                     # another account is independent
    change(db, first, state="accepted")
    change(db, second, **SEND)


def test_the_terms_of_an_order_never_change(db, key):
    first = intent(db, key)
    for name, value in dict(quantity=6, limit_price="191", account=account(db), payload_hash="b" * 64, session="t", role="exit",
                            generation="x", consent_expires_at="2027", typed_text="x", reserved_amount="1", instrument="MSFT",
                            idempotency_key="k", batch="b").items():
        refused(change, db, first, **{name: value}, match="terms")
    change(db, first, confirmed_at=NOW, updated_at=NOW)


def test_a_reservation_is_released_with_the_final_state_only(db, key):
    first = intent(db, key)
    refused(change, db, first, released_at=NOW)
    change(db, first, **SEND)
    refused(change, db, first, state="filled")
    refused(change, db, first, state="unknown", released_at=NOW)


def test_a_broker_order_is_a_fingerprint_with_one_intent(db, key):
    first, second = intent(db, key), intent(db, key)
    for raw in ("1000200030004", "A" * 64, "g" * 64):
        refused(change, db, first, broker_ref=raw)
    change(db, first, broker_ref="a" * 64)
    refused(change, db, second, broker_ref="a" * 64)
    for other in ("b" * 64, None):
        refused(change, db, first, broker_ref=other, match="has its broker order")


def test_orders_and_events_are_kept(db, key):
    first = intent(db, key)
    insert(db, "live_order_events", intent=first, to_state="prepared", reason="x", at=NOW)
    for sql in ("DELETE FROM live_order_intents", "DELETE FROM live_order_events", "UPDATE live_order_events SET reason='y'"):
        refused(db.execute, sql)
    refused(insert, db, "live_order_events", intent="nobody", to_state="x", reason="x", at=NOW)


LIMITS = dict(max_order_notional="1000", max_market_notional="500", max_position_pct="10", max_open_orders=5, daily_loss_pct="2")


@pytest.mark.parametrize("bad", [dict(max_order_notional="0"), dict(max_market_notional="1001"), dict(max_position_pct="100.5"),
                                 dict(max_open_orders=0), dict(max_open_orders="many"), dict(daily_loss_pct="-1"),
                                 dict(options_allowed=2), dict(max_order_notional=None), dict(kind="manual")])
def test_limits_are_bounded_and_options_start_off(db, key, bad):
    refused(insert, db, "live_risk_limits", **{**dict(account=key, updated_at=NOW), **LIMITS, **bad})
    insert(db, "live_risk_limits", account=key, updated_at=NOW, **LIMITS)
    assert db.execute("SELECT options_allowed FROM live_risk_limits").fetchall() == [(0,)]


RETIREMENT = dict(account_class="retirement", account_type="ira", execution="none")
ACTIVE = dict(kind="broker", activated_at=NOW, generation=NOW, confirmation_hash="x", limits="{}", updated_at=NOW)


@pytest.mark.parametrize("standing", [RETIREMENT, dict(account_type="unknown", execution="none"), dict(execution="none")])
def test_only_a_taxable_cash_or_margin_account_is_ever_active(db, key, standing):
    """The database refuses the activation, also when the row is there already, and ends it with the account's standing."""
    other = account(db, **standing)
    refused(insert, db, "live_execution_state", scope=other, account=other, **ACTIVE, match="taxable cash or margin")
    insert(db, "live_execution_state", scope=other, account=other, kind="broker", updated_at=NOW)
    refused(db.execute, f"UPDATE live_execution_state SET activated_at='{NOW}', generation='x', confirmation_hash='x', limits='{{}}' "
                        f"WHERE scope='{other}'", match="taxable cash or margin")
    insert(db, "live_execution_state", scope=key, account=key, rearm_needed=0, **ACTIVE)
    db.execute(f"UPDATE live_accounts SET {', '.join(f'{name}=?' for name in standing)} WHERE id=?", (*standing.values(), key))
    state = "SELECT activated_at, rearm_needed FROM live_execution_state WHERE scope=?"
    assert db.execute(state, (key,)).fetchone() == (None, 1)
    db.execute("UPDATE live_accounts SET account_class='taxable', account_type='margin', execution='locked' WHERE id=?", (key,))
    assert db.execute(state, (key,)).fetchone() == (None, 1)         # taxable again does not bring it back


def test_an_activation_cannot_be_moved_to_another_account(db, key):
    """H5: by no column of either table."""
    retired = account(db, **RETIREMENT)
    insert(db, "live_execution_state", scope=key, account=key, **ACTIVE)
    for foreign_keys in ("ON", "OFF"):
        db.execute(f"PRAGMA foreign_keys = {foreign_keys}")
        refused(db.execute, f"UPDATE live_execution_state SET scope='{retired}', account='{retired}' WHERE scope='{key}'",
                match="taxable cash or margin")
        refused(db.execute, f"UPDATE live_accounts SET id='lv_{'0' * 32}' WHERE id='{key}'", match="keeps its id")
    db.execute("UPDATE live_execution_state SET killed=1, killed_at='x' WHERE scope='global'")
    db.execute("UPDATE live_execution_state SET rearm_needed=1 WHERE scope<>'global'")          # what a kill does is never refused


def test_a_filled_quantity_only_grows(db, key):
    sent = intent(db, key)
    change(db, sent, **SEND)
    change(db, sent, state="partial", filled_quantity="3")
    refused(change, db, sent, filled_quantity="2.5", match="never goes back")
    refused(change, db, sent, filled_quantity=None, match="never goes back")
    change(db, sent, filled_quantity="10")


def test_the_kill_switch_is_one_row_and_an_activation_is_complete(db, key):
    assert db.execute("SELECT scope, killed, activated_at FROM live_execution_state").fetchall() == [("global", 0, None)]
    state = lambda **row: insert(db, "live_execution_state", updated_at=NOW, **row)
    active = dict(scope=key, account=key, kind="broker", activated_at=NOW, generation=NOW, confirmation_hash="x", limits="{}")
    for bad in (dict(scope="global"), dict(scope="other"), dict(scope=key), {**active, "scope": "x"}, {**active, "killed": 1},
                {**active, "generation": None}, {**active, "limits": None}, {**active, "limits": "{"}, {**active, "kind": None}):
        refused(state, **bad)
    state(**active)
    assert db.execute("SELECT rearm_needed FROM live_execution_state WHERE scope=?", (key,)).fetchone() == (1,)
    refused(db.execute, "UPDATE live_execution_state SET killed=1 WHERE scope='global'")        # a kill has its time
    refused(db.execute, f"UPDATE live_execution_state SET activated_at='{NOW}' WHERE scope='global'")


# ------------------------------------------------------------------------------- migration

def schema(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()


@pytest.mark.parametrize("version", [13, 14, 15])
def test_upgrades_reach_the_fresh_schema_and_keep_their_rows(tmp_path, version):
    fresh, path = tmp_path / "fresh.sqlite3", tmp_path / "old.sqlite3"
    database.migrate_database(fresh)
    with patch.object(database, "SCHEMA_VERSION", version):
        database.migrate_database(path)
    assert not TABLES & {row[1] for row in schema(path)}
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE paper_accounts SET cash='3210' WHERE id='live'")
        if version == 15:
            key = account(connection)
    for _ in range(2):
        database.migrate_database(path)
    assert schema(path) == schema(fresh) and TABLES <= {row[1] for row in schema(path)}
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (database.SCHEMA_VERSION,)
        assert connection.execute("SELECT cash FROM paper_accounts WHERE id='live'").fetchone() == ("3210",)
        assert connection.execute("SELECT count(*) FROM live_execution_state").fetchone() == (1,)
        assert version != 15 or connection.execute("SELECT id FROM live_accounts").fetchall() == [(key,)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_a_failing_v16_step_leaves_a_v15_database_as_it_was(tmp_path):
    path = tmp_path / "old.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 15):
        database.migrate_database(path)
    before = schema(path)

    def broken(connection):
        database._live_execution_tables(connection)
        raise RuntimeError("stop")
    with patch.dict(database.PRIMARY_MIGRATIONS, {16: broken}), pytest.raises(RuntimeError, match="stop"):
        database.migrate_database(path)
    assert schema(path) == before


def test_the_bars_database_gets_no_order_tables(temp_bars_db):
    assert not TABLES & {row[1] for row in schema(temp_bars_db)}
