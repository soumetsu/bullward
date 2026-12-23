"""Schema v15: the LIVE account registry (Prompt 87 C-be). Constraints, parity and upgrades."""
from contextlib import closing
import sqlite3
from unittest.mock import patch
from uuid import uuid4

import pytest

from backend import database, venues
from backend.workspace import DEFAULT_PROFILE_ID as PROFILE

NOW = "2026-12-23T15:00:00.000000+00:00"
FINGERPRINT = "ab" * 32
TABLES = {"live_accounts", "broker_bindings", "manual_holdings", "manual_valuations", "manual_imports"}
OPTION = dict(instrument="SPY270115C00600000", asset_type="option", underlying="SPY", expiry="2027-01-15",
              strike="600", option_type="CALL", multiplier=100)


@pytest.fixture
def db(temp_db):
    with closing(sqlite3.connect(temp_db, isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


def live_id():
    return "lv_" + uuid4().hex


def insert(db, table, **row):
    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))


def account(db, **changes):
    row = dict(id=live_id(), kind="manual", provider="manual", profile=PROFILE, name="Fidelity", created_at=NOW) | changes
    insert(db, "live_accounts", **row)
    return row["id"]


def broker(db, **changes):
    return account(db, **{**dict(kind="broker", provider="schwab", name="Schwab ••1234", fingerprint=FINGERPRINT,
                                 mask="••1234", account_class="taxable"), **changes})


def holding(db, key, **changes):
    insert(db, "manual_holdings", **{**dict(account=key, instrument="AAPL", asset_type="equity", quantity="1.5",
                                            updated_at=NOW), **changes})


def refused(db, make, *args, **changes):
    with pytest.raises(sqlite3.IntegrityError):
        make(db, *args, **changes)


@pytest.mark.parametrize("bad", ["lv_123", "lv_" + "A" * 32, "lv_" + "g" * 32, "lv_" + "a" * 33, "xx_" + "a" * 32,
                                 str(uuid4()), "live", "", None, b"lv_" + b"a" * 32])
def test_account_ids_have_one_format(db, bad):
    refused(db, account, id=bad)


def test_a_manual_row_carries_no_broker_identity(db):
    account(db)
    refused(db, account, fingerprint=FINGERPRINT)
    refused(db, account, mask="••1234")
    refused(db, account, provider="schwab")
    refused(db, account, execution="locked")
    refused(db, account, account_class="taxable")


def test_a_broker_row_needs_its_identity_and_holds_no_cash(db):
    refused(db, broker, fingerprint=None)
    refused(db, broker, mask=None)
    refused(db, broker, provider="manual")
    refused(db, broker, provider="etrade")
    refused(db, broker, fingerprint="12345678")                 # a raw number is never stored in its place
    refused(db, broker, manual_cash="10", manual_cash_at=NOW)
    broker(db)


def test_execution_is_none_or_locked_and_none_for_retirement(db):
    broker(db, execution="locked", account_type="margin")
    for number, bad in enumerate(("active", "enabled", None)):
        refused(db, broker, fingerprint=f"{number:064x}", execution=bad)
    retirement = dict(fingerprint="cd" * 32, account_type="ira", account_class="retirement")
    refused(db, broker, **retirement, execution="locked")
    refused(db, broker, fingerprint="cd" * 32, execution="locked")                      # the type is not known
    refused(db, broker, **{**retirement, "account_type": "margin"})                     # class and type agree
    refused(db, broker, **{**retirement, "account_class": "taxable"})
    refused(db, broker, **{**retirement, "account_class": None})
    refused(db, broker, **{**retirement, "account_class": "other"})
    broker(db, **retirement)


def test_a_fingerprint_has_one_active_row_per_provider(db):
    first = broker(db)
    refused(db, broker)
    broker(db, provider="webull")
    db.execute("UPDATE live_accounts SET status='archived', archived_at=? WHERE id=?", (NOW, first))
    broker(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE live_accounts SET status='active', archived_at=NULL WHERE id=?", (first,))


def test_status_and_its_time_agree(db):
    refused(db, account, status="archived")
    refused(db, account, archived_at=NOW)
    refused(db, account, status="deleted")


@pytest.mark.parametrize("cash", ["-1", "1e5", "", "1.2.3", "1.", ".5", "NaN", "9" * 33, b"5", "10000000000000"])
def test_manual_cash_is_bounded_decimal_text(db, cash):
    refused(db, account, manual_cash=cash, manual_cash_at=NOW)


def test_manual_cash_has_a_time(db):
    refused(db, account, manual_cash="10")
    account(db, manual_cash="10.25", manual_cash_at=NOW)


def test_a_holding_belongs_to_a_manual_account_only(db):
    manual, linked = account(db), broker(db)
    holding(db, manual)
    refused(db, holding, linked)
    refused(db, holding, linked, kind="broker")
    refused(db, holding, live_id())
    refused(db, holding, manual)                                # one row per instrument
    refused(db, holding, PROFILE, instrument="MSFT")


@pytest.mark.parametrize("quantity", ["0", "0.0", "-1", "1e5", "", "1.2.3", "x", None, b"5", "10000000000000"])
def test_quantities_are_positive_bounded_decimal_text(db, quantity):
    refused(db, holding, account(db), quantity=quantity)


def test_option_rows_carry_every_field_and_an_occ_key(db):
    manual = account(db)
    holding(db, manual, **OPTION)
    for name in ("underlying", "expiry", "strike", "option_type", "multiplier"):
        refused(db, holding, manual, **{**OPTION, "instrument": "SPY270115P00600000", name: None})
    refused(db, holding, manual, **{**OPTION, "instrument": "SPY"})
    refused(db, holding, manual, instrument="F270115C00012000")             # an option code is never a stock
    refused(db, holding, manual, instrument="MSFT", underlying="MSFT")
    refused(db, holding, manual, instrument="aapl")


def test_a_broker_valuation_is_a_single_total(db):
    manual, linked = account(db), broker(db)
    row = dict(day="2026-12-23", equity="1000.00", as_of=NOW)
    insert(db, "manual_valuations", account=manual, kind="manual", cash="1", positions_value="999", source="marks", **row)
    insert(db, "manual_valuations", account=linked, kind="broker", source="broker", **row)
    for bad in (dict(account=manual, kind="manual", source="marks"),                    # one row per date
                dict(account=linked, kind="broker", source="broker", day="2026-12-24", cash="5"),
                dict(account=linked, kind="broker", source="broker", day="2026-12-24", positions_value="5"),
                dict(account=linked, kind="manual", source="marks", day="2026-12-24"),
                dict(account=linked, kind="broker", source="marks", day="2026-12-24"),
                dict(account=manual, kind="manual", source="marks", day="12/24/2026"),
                *(dict(account=manual, kind="manual", source="marks", day="2026-12-24", **{name: bad})
                  for name in ("cash", "positions_value") for bad in ("garbage", "NaN", "-1", "1e5", ""))):
        with pytest.raises(sqlite3.IntegrityError):
            insert(db, "manual_valuations", **{**row, **bad})


def test_a_provider_login_has_one_owner(db):
    insert(db, "broker_bindings", provider="schwab", token_owner=PROFILE, connected_at=NOW)
    for row in (dict(provider="schwab", token_owner=PROFILE), dict(provider="webull", token_owner="nobody"),
                dict(provider="manual", token_owner=PROFILE), dict(provider=None, token_owner=PROFILE),
                dict(provider="webull", token_owner=None)):         # connected without an owner
        with pytest.raises(sqlite3.IntegrityError):
            insert(db, "broker_bindings", connected_at=NOW, **row)
    insert(db, "broker_bindings", provider="webull", token_owner=PROFILE)       # kept while disconnected


def test_an_id_exists_in_one_environment_only(db):
    paper, live = live_id(), account(db)
    db.execute("INSERT INTO paper_accounts (id, symbol, cash) VALUES (?, 'SPY', '1')", (paper,))
    with pytest.raises(sqlite3.IntegrityError, match="other environment"):
        account(db, id=paper)
    for sql in ("INSERT INTO paper_accounts (id, symbol, cash) VALUES (?, 'SPY', '1')",
                "INSERT INTO paper_portfolios (id, profile_id, name, symbol) VALUES (?, 'x', 'x', 'x')",
                "UPDATE paper_accounts SET id=? WHERE id='live'", "UPDATE paper_portfolios SET id=? WHERE id='live'"):
        with pytest.raises(sqlite3.IntegrityError, match="other environment"):
            db.execute(sql, (live,))
    with pytest.raises(sqlite3.IntegrityError, match="other environment"):
        db.execute("UPDATE live_accounts SET id=? WHERE id=?", (paper, live))


@pytest.mark.parametrize("enforced", ["ON", "OFF"])
def test_a_profile_with_live_rows_cannot_be_removed(db, enforced):
    for profile in ("p-live", "p-login", "p-empty"):
        db.execute("INSERT INTO workstation_profiles VALUES (?, 'x', 'x', '')", (profile,))
    account(db, profile="p-live", status="archived", archived_at=NOW)
    insert(db, "broker_bindings", provider="webull", token_owner="p-login")
    db.execute(f"PRAGMA foreign_keys = {enforced}")
    for profile in ("p-live", "p-login"):
        with pytest.raises(sqlite3.IntegrityError, match="LIVE accounts"):
            db.execute("DELETE FROM workstation_profiles WHERE id=?", (profile,))
        with pytest.raises(sqlite3.IntegrityError, match="LIVE accounts"):
            db.execute("UPDATE workstation_profiles SET id='moved' WHERE id=?", (profile,))
    db.execute("UPDATE workstation_profiles SET name='New name' WHERE id='p-live'")
    db.execute("UPDATE workstation_profiles SET id='p-moved' WHERE id='p-empty'")
    db.execute("DELETE FROM workstation_profiles WHERE id='p-moved'")


def test_looking_up_a_linked_account_uses_its_index(db):
    plan = db.execute("""EXPLAIN QUERY PLAN SELECT 1 FROM live_accounts WHERE provider='schwab' AND fingerprint='x'
                         AND status='active' AND profile<>'p'""").fetchall()
    assert "live_accounts_linked" in plan[0][-1] and "SCAN" not in plan[0][-1]


# ------------------------------------------------------------------------------- migration

def schema(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()


@pytest.mark.parametrize("version", [13, 14])
def test_upgrades_reach_the_fresh_schema_and_keep_paper_rows(tmp_path, version):
    fresh, path = tmp_path / "fresh.sqlite3", tmp_path / "old.sqlite3"
    database.migrate_database(fresh)
    with patch.object(database, "SCHEMA_VERSION", version):
        database.migrate_database(path)
    assert not TABLES & {row[1] for row in schema(path)}
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE paper_accounts SET cash='3210' WHERE id='live'")
    database.migrate_database(path)
    database.migrate_database(path)
    assert schema(path) == schema(fresh)
    assert TABLES <= {row[1] for row in schema(path)}
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (database.SCHEMA_VERSION,)
        assert connection.execute("SELECT version FROM schema_metadata").fetchone() == (database.SCHEMA_VERSION,)
        assert connection.execute("SELECT cash FROM paper_accounts WHERE id='live'").fetchone() == ("3210",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_a_failing_v15_step_leaves_a_v14_database_as_it_was(tmp_path):
    path = tmp_path / "old.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 14):
        database.migrate_database(path)
    before = schema(path)

    def broken(connection):
        connection.execute("CREATE TABLE half_done (id)")
        raise RuntimeError("stop")
    with patch.dict(database.PRIMARY_MIGRATIONS, {15: broken}), pytest.raises(RuntimeError, match="stop"):
        database.migrate_database(path)
    assert schema(path) == before


def test_the_bars_database_gets_no_live_tables(temp_bars_db):
    assert not TABLES & {row[1] for row in schema(temp_bars_db)}


def test_foreign_keys_are_checked_without_the_write_lock(tmp_path, monkeypatch):
    path, checks, connect = tmp_path / "old.sqlite3", [], sqlite3.connect
    with patch.object(database, "SCHEMA_VERSION", 14):
        database.migrate_database(path)

    class Watched(sqlite3.Connection):
        def execute(self, sql, *args):
            if "foreign_key_check" in sql:
                checks.append(self.in_transaction)
            return super().execute(sql, *args)
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **options: connect(*args, factory=Watched, **options))
    database.migrate_database(path)
    assert checks and not any(checks)


def test_an_upgrade_refuses_broken_references_and_changes_nothing(tmp_path):
    path = tmp_path / "old.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 14):
        database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO watchlists VALUES ('w', 'nobody', 'Orphan', NULL, '[]')")
    before = schema(path)
    with pytest.raises(RuntimeError, match="foreign key"):
        database.migrate_database(path)
    assert schema(path) == before


def test_the_order_detail_poll_uses_the_working_ticket_index(temp_db):
    """No extra v15 index: v14's partial index already serves the poll."""
    seen = []
    with closing(sqlite3.connect(temp_db)) as connection:
        connection.row_factory = sqlite3.Row
        connection.set_trace_callback(seen.append)
        venues._awaited_details(connection, "book")
        connection.set_trace_callback(None)
        plans = {sql: " | ".join(row["detail"] for row in connection.execute("EXPLAIN QUERY PLAN " + sql))
                 for sql in seen if "tickets" in sql or "automation_positions p" in sql}
    first = next(plan for sql, plan in plans.items() if sql.startswith("SELECT id FROM tickets"))
    assert "USING INDEX tickets_working (book=?)" in first
    for plan in plans.values():
        assert not any(f"SCAN {name}" in plan for name in ("tickets", "p", "t"))
