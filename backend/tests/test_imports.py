"""CSV replace, update and append for paper portfolios and watchlists (Prompt 87, B-be)."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from backend import (auth, database, decisions, imports, liquidation, main, paper, paper_automation as pa, standing,
                     workspace)
from backend.observations import record_observation

PROFILE = workspace.DEFAULT_PROFILE_ID
HEAD = "Symbol,Quantity,Price,Cost Basis\n"
MODULES = ("backend.imports", "backend.workspace", "backend.lists", "backend.paper", "backend.liquidation")


class Clock(datetime):
    current = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)      # Tuesday 11:00 ET

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def clock():
    Clock.current = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    patches = [patch(f"{module}.datetime", Clock) for module in MODULES]
    # These tests are about the books after a fill on an older trade, which test_order_hours keeps out of a new order.
    patches.append(patch("backend.paper._in_session", return_value=True))
    for item in patches:
        item.start()
    yield Clock
    for item in patches:
        item.stop()


@pytest.fixture
def http(temp_db, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    auth._failures.clear()
    imports._previews.clear()
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


def trade(db, symbol, price, at):
    record_observation(db, {"id": symbol, "time": int(at.timestamp() * 1000), "price": price}, at)


def make_book(db, name="Imported", rows="AAPL,10,100,900\nMSFT,5,200,1100\n", cash=1000):
    return workspace.create_portfolio(db, PROFILE, workspace.PortfolioCreate(name=name, holdings_csv=HEAD + rows),
                                      starting_cash=cash)["id"]


def older_book(db):
    """A portfolio imported on Monday, with Monday closes and Tuesday prints for both holdings."""
    Clock.current = datetime(2026, 12, 21, 16, 0, tzinfo=UTC)
    book = make_book(db)
    close, print_at = datetime(2026, 12, 21, 20, 59, tzinfo=UTC), datetime(2026, 12, 22, 15, 59, tzinfo=UTC)
    for symbol, prior, latest in (("AAPL", 100, 110), ("MSFT", 200, 190), ("NVDA", 50, 60)):
        trade(db, symbol, prior, close)
        trade(db, symbol, latest, print_at)
    Clock.current = datetime(2026, 12, 22, 16, 0, tzinfo=UTC)
    return book


def summary(db, book):
    return next(p for p in workspace.workspace(db)["portfolios"] if p["id"] == book)


def held(db, book):
    return {p["symbol"]: p["shares"] for p in summary(db, book)["positions"]}


def preview(http, target, mode, rows, kind="portfolios", head=HEAD):
    return http.post(f"/api/{kind}/{target}/import/preview", json={"mode": mode, "data": head + rows})


def apply(http, target, preview_id, confirm=None, kind="portfolios"):
    body = {"preview_id": preview_id} | ({"confirm": confirm} if confirm is not None else {})
    return http.post(f"/api/{kind}/{target}/import/apply", json=body)


def run_import(http, target, mode, rows, confirm=None, kind="portfolios", head=HEAD):
    shown = preview(http, target, mode, rows, kind, head)
    assert shown.status_code == 200, shown.text
    done = apply(http, target, shown.json()["preview_id"], confirm, kind)
    assert done.status_code == 200, done.text
    return shown.json(), done.json()


def symbols(body, group):
    return [row["symbol"] for row in body["rows"][group]]


def table(db, name):
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(f"SELECT * FROM {name}").fetchall()


def ledger(db):
    return [table(db, name) for name in ("paper_orders", "paper_fills", "paper_pnl", "opening_positions", "tickets",
                                         "portfolio_contributions", "paper_portfolios")]


# ---------------------------------------------------------------------------- previews

def test_preview_per_mode_lists_every_group_with_row_numbers(http, temp_db):
    book = make_book(temp_db)
    rows = "AAPL,10,100,900\nMSFT,6,200,1300\nNVDA,3,50,120\nTSLA,1.5,300,400\nAMD,1,5,5\nAMD,2,5,5\n"
    before = ledger(temp_db)
    update = preview(http, book, "update", rows).json()
    assert (symbols(update, "added"), symbols(update, "modified"), symbols(update, "removed"),
            symbols(update, "unchanged")) == (["NVDA"], ["MSFT"], [], ["AAPL"])
    # A duplicated ticker rejects every one of its rows: neither quantity can be trusted.
    assert [(r["row"], r["symbol"]) for r in update["rows"]["rejected"]] == [(5, "TSLA"), (6, "AMD"), (7, "AMD")]
    assert "whole shares" in update["rows"]["rejected"][0]["reason"]
    changed = update["rows"]["modified"][0]
    assert changed["row"] == 3
    assert changed["before"]["shares"] == 5 and changed["after"]["shares"] == 6
    assert (Decimal(changed["before"]["basis"]), Decimal(changed["after"]["basis"])) == (1100, 1300)
    assert update["totals"]["modified"] == 1 and update["totals"]["rejected"] == 3 and update["can_apply"]

    append = preview(http, book, "append", rows).json()
    assert symbols(append, "added") == ["NVDA"] and not append["rows"]["modified"]
    assert {r["symbol"]: r["row"] for r in append["rows"]["rejected"]} == {"TSLA": 5, "AMD": 7, "AAPL": 2, "MSFT": 3}
    assert "update" in next(r for r in append["rows"]["rejected"] if r["symbol"] == "AAPL")["reason"].lower()

    replace = preview(http, book, "replace", "AAPL,10,100,900\nNVDA,3,50,120\n").json()
    assert (symbols(replace, "added"), symbols(replace, "removed"), symbols(replace, "unchanged")) == (
        ["NVDA"], ["MSFT"], ["AAPL"])
    assert replace["rows"]["removed"][0]["row"] is None and replace["rows"]["removed"][0]["after"] is None
    assert ledger(temp_db) == before and not table(temp_db, "import_batches")   # a preview writes nothing


def test_replace_is_blocked_while_the_file_has_invalid_rows(http, temp_db):
    book = make_book(temp_db)
    shown = preview(http, book, "replace", "AAPL,x,100,900\nNVDA,3,50,120\n").json()
    assert not shown["can_apply"] and "row 2" in shown["blockers"][0].lower()
    assert "AAPL" not in symbols(shown, "removed")          # an unreadable row is never read as "sold everything"
    assert apply(http, book, shown["preview_id"], "Imported").status_code == 409
    assert held(temp_db, book) == {"AAPL": 10, "MSFT": 5}


@pytest.mark.parametrize("mode", ["append", "update", "replace"])
def test_zero_and_negative_prices_are_rejected(http, temp_db, mode):
    book = make_book(temp_db)
    head = "Symbol,Quantity,Price,Value $,Cost Basis\n"
    bad = "AAPL,11,0,,900\nNVDA,3,-50,,120\nTSLA,1,300,0,400\nAMD,1,5,-5,5\nIBM,2,0,400,300\nGLD,-2,100,,50\n"
    shown = preview(http, book, mode, bad + "QQQ,1,500,,450\n", head=head).json()
    assert [(r["row"], r["symbol"]) for r in shown["rows"]["rejected"]] == [
        (2, "AAPL"), (3, "NVDA"), (4, "TSLA"), (5, "AMD"), (6, "IBM"), (7, "GLD")]
    reasons = [r["reason"] for r in shown["rows"]["rejected"]]
    assert reasons[:5] == ["Price must be above zero"] * 5 and "whole shares" in reasons[5]
    assert symbols(shown, "added") == ["QQQ"] and not shown["rows"]["modified"]
    applied = apply(http, book, shown["preview_id"], "Imported")
    if mode == "replace":                                             # a replacement needs every row
        assert not shown["can_apply"] and applied.status_code == 409
        assert held(temp_db, book) == {"AAPL": 10, "MSFT": 5}
    else:
        assert applied.status_code == 200 and held(temp_db, book) == {"AAPL": 10, "MSFT": 5, "QQQ": 1}


@pytest.mark.parametrize("data, status", [("Ticker,Quantity\nAAPL,1\n", 422), ('Symbol,Quantity\n"AAPL,1\n', 422),
                                          ("", 422), ("Symbol\n" + "A" * 2_000_001, 422),
                                          ("Symbol,Quantity\n\ud800,1\n", 422)])
def test_unreadable_files_are_refused(http, temp_db, data, status):
    body = json.dumps({"mode": "append", "data": data})
    assert http.post("/api/portfolios/live/import/preview", content=body).status_code == status


def test_expanded_broker_export_is_accepted(http, temp_db):
    book = make_book(temp_db)
    head = "Symbol,Product Class,Quantity,Price,Value $,BofA Rating,Unit Cost,Cost Basis,Gain/Loss $\n"
    rows = 'NVDA,Equity,3,$50.00,"$1,150.00",40.00,"$1,120.00",$30.00\n990156937,Cash,,,$25.00,,,,\n'
    shown = preview(http, book, "append", rows, head=head).json()
    assert shown["rows"]["added"][0]["after"]["shares"] == 3
    assert Decimal(shown["rows"]["added"][0]["after"]["basis"]) == 1120
    assert any("cash" in w.lower() for w in shown["warnings"])


# ---------------------------------------------------------------------------- apply

def test_apply_append_update_and_replace(http, temp_db):
    book = make_book(temp_db)
    before, identity = ledger(temp_db), summary(temp_db, book)
    run_import(http, book, "append", "NVDA,3,50,120\nAAPL,99,1,1\n")
    assert held(temp_db, book) == {"AAPL": 10, "MSFT": 5, "NVDA": 3}
    run_import(http, book, "update", "MSFT,7,200,1500\nAMD,2,30,50\n")
    assert held(temp_db, book) == {"AAPL": 10, "MSFT": 7, "NVDA": 3, "AMD": 2}
    details = {d["symbol"]: d for d in summary(temp_db, book)["position_details"]}
    assert Decimal(details["MSFT"]["basis"]) == 1500 and Decimal(details["AAPL"]["basis"]) == 900
    _, done = run_import(http, book, "replace", "AMD,2,30,50\nTSLA,4,300,1000\n", "Imported")
    assert held(temp_db, book) == {"AMD": 2, "TSLA": 4}
    assert ledger(temp_db) == before                         # no order, fill, P&L or funding row was written
    after = summary(temp_db, book)
    assert [after[key] for key in ("id", "name", "symbol", "cash", "starting_cash", "profile_id")] == [
        identity[key] for key in ("id", "name", "symbol", "cash", "starting_cash", "profile_id")]
    with closing(sqlite3.connect(temp_db)) as connection:
        assert connection.execute("""SELECT book,watchlist,mode,added,modified,removed,unchanged,rejected,profile
                                     FROM import_batches WHERE id=?""", (done["batch_id"],)).fetchone() == (
            book, None, "replace", 1, 0, 3, 1, 0, PROFILE)
        assert dict(connection.execute("SELECT symbol,quantity FROM portfolio_adjustments WHERE batch=?",
                                       (done["batch_id"],))) == {"AAPL": -10, "MSFT": -7, "NVDA": -3, "TSLA": 4}
        assert connection.execute("SELECT realized FROM paper_accounts WHERE id=?", (book,)).fetchone() == ("0",)


def test_the_primary_symbol_and_the_built_in_portfolio_work(http, temp_db):
    with paper.transaction(temp_db) as connection:
        primary = connection.execute("SELECT symbol FROM paper_accounts WHERE id='live'").fetchone()[0]
        name = connection.execute("SELECT name FROM paper_portfolios WHERE id='live'").fetchone()[0]
    run_import(http, "live", "append", f"{primary},4,100,300\n")
    assert held(temp_db, "live") == {primary: 4}
    run_import(http, "live", "replace", "NVDA,1,50,40\n", name)
    assert held(temp_db, "live") == {"NVDA": 1}


def test_replace_needs_the_typed_name(http, temp_db):
    book = make_book(temp_db)
    shown = preview(http, book, "replace", "NVDA,3,50,120\n").json()
    for confirm in (None, "", "imported"):
        refused = apply(http, book, shown["preview_id"], confirm)
        assert refused.status_code == 422 and "Imported" in refused.json()["detail"]
    assert held(temp_db, book) == {"AAPL": 10, "MSFT": 5}
    assert apply(http, book, shown["preview_id"], "Imported").status_code == 200


def test_stale_reused_expired_and_misdirected_previews_are_refused(http, temp_db, monkeypatch):
    book, other = make_book(temp_db), make_book(temp_db, "Other")
    first = preview(http, book, "append", "NVDA,3,50,120\n").json()["preview_id"]
    second = preview(http, book, "append", "AMD,3,50,120\n").json()["preview_id"]
    assert apply(http, other, first).status_code == 409                       # bound to its own portfolio
    assert apply(http, first, first).status_code in (404, 422)
    assert apply(http, book, first).status_code == 200
    assert apply(http, book, first).status_code == 409                        # single use
    stale = apply(http, book, second)
    assert stale.status_code == 409 and "changed" in stale.json()["detail"]
    assert held(temp_db, book) == {"AAPL": 10, "MSFT": 5, "NVDA": 3}
    third = preview(http, book, "append", "AMD,3,50,120\n").json()["preview_id"]
    late = imports.monotonic() + imports.PREVIEW_SECONDS + 1
    monkeypatch.setattr(imports, "monotonic", lambda: late)
    assert apply(http, book, third).status_code == 409
    assert "AMD" not in held(temp_db, book)


@pytest.mark.parametrize("change", ["fill", "order", "resume"])
def test_changes_between_the_plan_and_the_write_lock_are_caught(http, temp_db, monkeypatch, change):
    book = make_book(temp_db)
    preview_id = preview(http, book, "replace", "NVDA,3,50,120\n").json()["preview_id"]
    planned = imports._adjustments

    def late(*args):
        rows = planned(*args)
        if change == "order":
            guard(temp_db, book, "order")
        elif change == "resume":
            pa.start_automation(temp_db, pa.AutomationStart(legacy_mode=True, symbol="SPY", book=book, mode="sma"))
        else:
            with paper.transaction(temp_db) as c:
                c.execute("UPDATE paper_positions SET shares=9 WHERE account_id=? AND symbol='AAPL'", (book,))
        return rows

    monkeypatch.setattr(imports, "_adjustments", late)
    refused = apply(http, book, preview_id, "Imported")
    assert refused.status_code == 409
    assert {"fill": "changed", "order": "AAPL", "resume": "Pause"}[change] in refused.json()["detail"]
    assert set(held(temp_db, book)) == {"AAPL", "MSFT"} and not table(temp_db, "import_batches")


def test_preview_memory_is_bounded(http, temp_db):
    first = preview(http, "live", "append", "NVDA,3,50,120\n").json()["preview_id"]
    for _ in range(imports.MAX_PREVIEWS):
        preview(http, "live", "append", "NVDA,3,50,120\n")
    assert len(imports._previews) == imports.MAX_PREVIEWS
    assert apply(http, "live", first).status_code == 409


def test_failed_apply_leaves_nothing_behind(http, temp_db):
    book = make_book(temp_db)
    preview_id = preview(http, book, "replace", "NVDA,3,50,120\nTSLA,4,300,1000\n").json()["preview_id"]
    with paper.transaction(temp_db) as connection:       # the second adjustment row fails inside the transaction
        connection.execute("""CREATE TRIGGER broken BEFORE INSERT ON portfolio_adjustments
            WHEN new.symbol='TSLA' BEGIN SELECT RAISE(ABORT, 'controlled failure'); END""")
    before = [table(temp_db, n) for n in ("paper_accounts", "paper_positions")]
    with pytest.raises(sqlite3.IntegrityError, match="controlled failure"):
        apply(http, book, preview_id, "Imported")
    assert [table(temp_db, n) for n in ("paper_accounts", "paper_positions")] == before
    assert not table(temp_db, "import_batches") and not table(temp_db, "portfolio_adjustments")


# ---------------------------------------------------------------------------- returns

def test_replace_and_update_create_no_gain_or_loss_on_the_day(http, temp_db):
    book = older_book(temp_db)
    before = summary(temp_db, book)
    assert Decimal(before["day_change"]) == 10 * 10 - 5 * 10          # AAPL +10 each, MSFT -10 each
    run_import(http, book, "update", "AAPL,20,500,1\n")               # valued at the stored 110, not the file's 500
    updated = summary(temp_db, book)
    assert Decimal(updated["value"]) == Decimal(before["value"]) + 10 * 110
    run_import(http, book, "replace", "NVDA,8,55,300\n", "Imported")
    after = summary(temp_db, book)
    assert Decimal(after["value"]) == 1000 + 8 * 60
    for item in (updated, after):
        assert Decimal(item["day_change"]) == Decimal(before["day_change"])
        assert Decimal(item["gain_loss"]) == Decimal(before["gain_loss"])
    trade(temp_db, "NVDA", 61, datetime(2026, 12, 22, 16, 1, tzinfo=UTC))
    Clock.current = datetime(2026, 12, 22, 16, 2, tzinfo=UTC)
    moved = summary(temp_db, book)                                    # real movement after the import still counts
    assert Decimal(moved["day_change"]) - Decimal(after["day_change"]) == 8
    trade(temp_db, "NVDA", 63, datetime(2026, 12, 22, 20, 59, tzinfo=UTC))
    trade(temp_db, "NVDA", 64, datetime(2026, 12, 23, 15, 0, tzinfo=UTC))
    Clock.current = datetime(2026, 12, 23, 15, 1, tzinfo=UTC)         # the next day measures only what is still held
    assert Decimal(summary(temp_db, book)["day_change"]) == 8


def test_an_import_on_the_creation_day_and_unpriced_symbols_use_the_file_price(http, temp_db):
    book = make_book(temp_db)                                         # nothing stored for any symbol
    before = summary(temp_db, book)
    shown, _ = run_import(http, book, "replace", "AAPL,30,120,3000\nTSLA,3,300,1000\n", "Imported")
    assert {r["symbol"]: r["price_source"] for r in shown["rows"]["added"] + shown["rows"]["modified"]} == {
        "TSLA": "file price", "AAPL": "file price"}
    assert shown["rows"]["removed"][0]["price_source"] == "import"
    after = summary(temp_db, book)
    assert Decimal(after["value"]) == 1000 + 3600 + 900
    assert Decimal(after["day_change"]) == Decimal(before["day_change"]) == 0
    assert Decimal(after["gain_loss"]) == Decimal(before["gain_loss"])
    trade(temp_db, "TSLA", 310, Clock.current + timedelta(minutes=1))
    Clock.current += timedelta(minutes=2)
    assert Decimal(summary(temp_db, book)["day_change"]) == 30


def test_an_unpriced_append_to_an_older_portfolio_keeps_the_daily_change(http, temp_db):
    book = older_book(temp_db)
    before = summary(temp_db, book)
    run_import(http, book, "append", "TSLA,3,300,1000\n")
    after = summary(temp_db, book)
    assert Decimal(after["day_change"]) == Decimal(before["day_change"])
    assert Decimal(after["value"]) - Decimal(before["value"]) == 900


def test_a_basis_only_update_moves_no_money(http, temp_db):
    book = older_book(temp_db)
    before = summary(temp_db, book)
    shown, _ = run_import(http, book, "update", "AAPL,10,110,950\n")
    assert Decimal(shown["rows"]["modified"][0]["flow"]) == 0
    after = summary(temp_db, book)
    assert after["value"] == before["value"] and Decimal(after["gain_loss"]) == Decimal(before["gain_loss"])
    assert {d["symbol"]: Decimal(d["basis"]) for d in after["position_details"]}["AAPL"] == 950


def before_the_open(db):
    """The older portfolio on Tuesday 08:00 ET: every stored mark is still Monday's close."""
    Clock.current = datetime(2026, 12, 21, 16, 0, tzinfo=UTC)
    book = make_book(db)
    for symbol, price in (("AAPL", 100), ("MSFT", 200), ("NVDA", 40)):
        trade(db, symbol, price, datetime(2026, 12, 21, 20, 59, tzinfo=UTC))
    Clock.current = datetime(2026, 12, 22, 13, 0, tzinfo=UTC)
    return book


def test_a_mark_from_an_earlier_session_gives_way_to_the_file_price(http, temp_db):
    book = before_the_open(temp_db)
    before = summary(temp_db, book)
    assert Decimal(before["day_change"]) == 0
    shown, _ = run_import(http, book, "append", "NVDA,8,55,300\n")
    [row] = shown["rows"]["added"]
    assert row["price_source"] == "file price" and Decimal(row["flow"]) == 8 * 55 and not shown["warnings"]
    after = summary(temp_db, book)
    assert Decimal(after["day_change"]) == 0 and Decimal(after["gain_loss"]) == Decimal(before["gain_loss"])
    trade(temp_db, "NVDA", 57, datetime(2026, 12, 22, 13, 1, tzinfo=UTC))
    Clock.current = datetime(2026, 12, 22, 13, 2, tzinfo=UTC)
    moved = summary(temp_db, book)
    assert Decimal(moved["day_change"]) == 8 * 2                      # from the file's 55, not Monday's 40
    assert Decimal(moved["gain_loss"]) - Decimal(before["gain_loss"]) == 8 * 2


def test_a_resized_holding_gains_only_from_the_file_price(http, temp_db):
    book = before_the_open(temp_db)
    run_import(http, book, "update", "AAPL,20,110,2000\n")
    trade(temp_db, "AAPL", 111, datetime(2026, 12, 22, 13, 1, tzinfo=UTC))
    Clock.current = datetime(2026, 12, 22, 13, 2, tzinfo=UTC)
    assert Decimal(summary(temp_db, book)["day_change"]) == 20


@pytest.mark.parametrize("at", [datetime(2026, 12, 22, 12, 30, tzinfo=UTC),       # Tuesday premarket
                                datetime(2026, 12, 22, 1, 30, tzinfo=UTC)])       # its overnight session, Mon 20:30 ET
def test_a_mark_from_the_current_session_is_used(http, temp_db, at):
    book = before_the_open(temp_db)
    trade(temp_db, "NVDA", 60, at)
    shown = preview(http, book, "append", "NVDA,8,55,300\n").json()
    [row] = shown["rows"]["added"]
    assert row["price_source"] == "session mark" and Decimal(row["flow"]) == 8 * 60 and not shown["warnings"]


def test_the_latest_session_stays_current_until_the_next_one_opens(http, temp_db):
    trade(temp_db, "NVDA", 60, datetime(2026, 12, 24, 17, 59, tzinfo=UTC))        # half day before Christmas
    def source():
        return preview(http, "live", "append", "NVDA,8,55,300\n").json()["rows"]["added"][0]["price_source"]
    Clock.current = datetime(2026, 12, 26, 16, 0, tzinfo=UTC)                     # Saturday after the holiday
    assert source() == "session mark"
    Clock.current = datetime(2026, 12, 28, 13, 0, tzinfo=UTC)                     # Monday premarket
    assert source() == "file price"


def test_a_stale_mark_without_a_file_price_is_used_and_warned(http, temp_db):
    book = before_the_open(temp_db)
    before = summary(temp_db, book)
    shown, _ = run_import(http, book, "replace", "MSFT,5,210,1100\n", "Imported")
    [row] = shown["rows"]["removed"]                                  # AAPL is not in the file
    assert row["price_source"] == "stale mark 2026-12-21" and Decimal(row["flow"]) == -1000
    assert any("AAPL (2026-12-21)" in w for w in shown["warnings"])
    after = summary(temp_db, book)
    assert Decimal(after["day_change"]) == 0 and Decimal(after["gain_loss"]) == Decimal(before["gain_loss"])
    # A cost-only change moves no shares, so an old mark needs neither a new price nor a warning.
    shown, _ = run_import(http, book, "update", "MSFT,5,210,1000\n")
    assert Decimal(shown["rows"]["modified"][0]["flow"]) == 0 and not shown["warnings"]
    assert Decimal(summary(temp_db, book)["value"]) == Decimal(after["value"])


def test_standing_net_equity_treats_an_import_as_a_contribution(http, temp_db):
    book = older_book(temp_db)
    trade(temp_db, "TSLA", 100, datetime(2026, 12, 1, 16, 0, tzinfo=UTC))      # an old trade below the file price
    start = Clock.current - timedelta(minutes=30)
    with paper.transaction(temp_db) as c:
        assert standing._ensure_day(c, book, start)
        row = standing._read_day(c, book, standing._day(start))
        base = standing._net_equity(c, book, Clock.current, row)
    # AMD has no stored price: the engine values it at cost ($900) until a trade arrives, the import at $200.
    run_import(http, book, "replace", "NVDA,8,55,300\nAMD,2,100,900\nTSLA,1,300,100\n", "Imported")

    def net(now):
        with paper.transaction(temp_db) as c:
            return standing._net_equity(c, book, now, row)

    # The upper bound of a supervisor pass that read its clock before the import cannot hide the flow.
    assert net(Clock.current) == net(start) == base
    trade(temp_db, "AMD", 100, Clock.current + timedelta(minutes=1))           # first trade at the import price
    assert net(Clock.current + timedelta(minutes=2)) == base
    trade(temp_db, "AMD", 90, Clock.current + timedelta(minutes=2))
    assert net(Clock.current + timedelta(minutes=3)) == base - 20
    with paper.transaction(temp_db) as c:      # a day opened by a pass that read its clock before the import
        c.execute("DELETE FROM standing_portfolio_days")
        assert standing._ensure_day(c, book, start)
        row = standing._read_day(c, book, standing._day(start))
        assert standing._net_equity(c, book, Clock.current, row) == Decimal(row["baseline"])


def test_closed_positions_and_frozen_accounts_include_the_import(http, temp_db):
    book = older_book(temp_db)
    run_import(http, book, "update", "AAPL,20,110,2000\n")
    cutoff = paper.stamp(Clock.current)
    trade(temp_db, "AAPL", 110, Clock.current)
    with closing(sqlite3.connect(temp_db)) as c:
        c.row_factory = sqlite3.Row
        account = decisions._historical_account(c, "AAPL", book, cutoff, 10**9, 10**9)
        assert (account["shares"], Decimal(account["cash"])) == (20, 1000)
        earlier = paper.stamp(Clock.current - timedelta(hours=1))
        assert decisions._historical_account(c, "AAPL", book, earlier, 10**9, 10**9)["shares"] == 10
    Clock.current += timedelta(minutes=1)
    with paper.transaction(temp_db) as c:
        order = paper.submit_order(c, book, "AAPL", "close", uuid4().hex, None, None)
        quote = c.execute("SELECT max(id) FROM observations").fetchone()[0]
        paper.fill_manual(c, book, "AAPL", order, None, quote)
    [closed] = paper.closed_positions(temp_db, book, "all", now=Clock.current)["items"]
    assert closed["shares"] == 20 and Decimal(closed["gain"]) == 20 * 110 - 2000
    with closing(sqlite3.connect(temp_db)) as c:
        assert Decimal(c.execute("SELECT realized FROM paper_accounts WHERE id=?", (book,)).fetchone()[0]) == 200
        c.row_factory = sqlite3.Row
        later = paper.stamp(Clock.current + timedelta(minutes=1))
        assert decisions._historical_account(c, "AAPL", book, later, 10**9, 10**9)["shares"] == 0
    Clock.current += timedelta(minutes=1)
    run_import(http, book, "append", "AAPL,3,110,300\n")                       # bought back outside the ledger
    with closing(sqlite3.connect(temp_db)) as c:
        c.row_factory = sqlite3.Row
        later = paper.stamp(Clock.current + timedelta(minutes=1))
        assert decisions._historical_account(c, "AAPL", book, later, 10**9, 10**9)["shares"] == 3


def test_an_import_is_not_marked_with_candles_from_before_it(http, temp_db):
    base = Clock.current
    for minute in range(3):
        trade(temp_db, "NVDA", 50 + minute, base - timedelta(minutes=10 - minute))
    run_import(http, "live", "append", "NVDA,3,50,120\n")
    Clock.current += timedelta(seconds=30)
    paper.process_live_account(temp_db)
    assert not table(temp_db, "paper_pnl")
    trade(temp_db, "NVDA", 60, base + timedelta(minutes=1))
    Clock.current = base + timedelta(minutes=3)
    paper.process_live_account(temp_db)
    [row] = table(temp_db, "paper_pnl")
    assert row[3] == "Candle close" and Decimal(row[12]) == 3 * 60 - 120


# ---------------------------------------------------------------------------- Round 3: Gemini review F1 to F4

WEDNESDAY = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)


def next_day(db, prices, minute=0):
    at = WEDNESDAY + timedelta(minutes=minute)
    for symbol, price in prices.items():
        trade(db, symbol, price, at)
    Clock.current = at + timedelta(seconds=30)


@pytest.mark.parametrize("premarket", [None, 60])
def test_f1_the_import_price_is_the_next_days_reference(http, temp_db, premarket):
    """Monday closed at $40; the import valued NVDA at $60 (file or premarket mark); Tuesday has no regular print."""
    book = before_the_open(temp_db)
    if premarket:
        trade(temp_db, "NVDA", premarket, datetime(2026, 12, 22, 12, 59, tzinfo=UTC))
    run_import(http, book, "append", "NVDA,100,60,6000\n")
    for symbol, price in (("AAPL", 100), ("MSFT", 200)):
        trade(temp_db, symbol, price, datetime(2026, 12, 22, 20, 59, tzinfo=UTC))
    next_day(temp_db, {"AAPL": 100, "MSFT": 200, "NVDA": 60})
    assert Decimal(summary(temp_db, book)["day_change"]) == 0
    next_day(temp_db, {"NVDA": 61}, 1)
    assert Decimal(summary(temp_db, book)["day_change"]) == 100


def test_f1_a_resized_holding_also_starts_the_next_day_at_the_import_price(http, temp_db):
    book = before_the_open(temp_db)
    run_import(http, book, "update", "AAPL,20,110,2000\n")
    trade(temp_db, "MSFT", 200, datetime(2026, 12, 22, 20, 59, tzinfo=UTC))
    next_day(temp_db, {"AAPL": 110, "MSFT": 200})
    assert Decimal(summary(temp_db, book)["day_change"]) == 0


def test_f1_an_import_day_close_stays_the_reference(http, temp_db):
    book = before_the_open(temp_db)
    run_import(http, book, "append", "NVDA,100,60,6000\n")
    for symbol, price in (("AAPL", 100), ("MSFT", 200), ("NVDA", 63)):
        trade(temp_db, symbol, price, datetime(2026, 12, 22, 20, 59, tzinfo=UTC))
    next_day(temp_db, {"AAPL": 100, "MSFT": 200, "NVDA": 64})
    assert Decimal(summary(temp_db, book)["day_change"]) == 100


def drifting(monkeypatch, db, ticks):
    """Commit one market trade per attempt after the import was valued and before it takes the write lock."""
    planned, prices, attempts = imports._adjustments, iter(ticks), []

    def valued(*args):
        rows = planned(*args)
        attempts.append(1)
        for symbol, price in next(prices, ()):
            Clock.current += timedelta(seconds=1)
            trade(db, symbol, price, Clock.current)
            Clock.current += timedelta(seconds=1)
        return rows

    monkeypatch.setattr(imports, "_adjustments", valued)
    return attempts


@pytest.mark.parametrize("mode, rows", [("append", "NVDA,100,60,6000\n"), ("replace", "NVDA,100,60,6000\n")])
def test_f2_a_trade_before_the_write_lock_makes_no_gain_or_loss(http, temp_db, monkeypatch, mode, rows):
    book = older_book(temp_db)
    with paper.transaction(temp_db) as c:
        assert standing._ensure_day(c, book, Clock.current - timedelta(minutes=5))
        day = standing._read_day(c, book, standing._day(Clock.current))
    before = summary(temp_db, book)
    preview_id = preview(http, book, mode, rows).json()["preview_id"]
    attempts = drifting(monkeypatch, temp_db, [[("NVDA", 55), ("AAPL", 105)]])
    assert apply(http, book, preview_id, "Imported").status_code == 200 and len(attempts) == 2
    after = summary(temp_db, book)
    moved = 10 * (105 - 110)                                          # AAPL really fell while it was held
    for key in ("day_change", "gain_loss"):
        assert Decimal(after[key]) - Decimal(before[key]) == moved
    Clock.current += timedelta(seconds=1)
    trade(temp_db, "NVDA", 55, Clock.current)                         # the next print is flat
    with paper.transaction(temp_db) as c:
        assert standing._net_equity(c, book, Clock.current, day) - Decimal(day["baseline"]) == moved


def test_f2_prices_that_keep_moving_refuse_the_import(http, temp_db, monkeypatch):
    book = older_book(temp_db)
    preview_id = preview(http, book, "append", "NVDA,100,60,6000\n").json()["preview_id"]
    drifting(monkeypatch, temp_db, [[("NVDA", 50 + n)] for n in range(10)])
    refused = apply(http, book, preview_id)
    assert refused.status_code == 409 and "prices" in refused.json()["detail"]
    assert "NVDA" not in held(temp_db, book) and not table(temp_db, "import_batches")
    monkeypatch.undo()
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    assert apply(http, book, preview_id).status_code == 200           # nothing was written, so the preview still holds


def manual(db, book, symbol, action, quantity):
    """A manual market order pinned to the displayed trade."""
    with paper.transaction(db) as c:
        order = paper.submit_order(c, book, symbol, action, uuid4().hex, quantity, None)
        return paper.fill_manual(c, book, symbol, order, None, paper._last_trade(c, symbol)["id"])


def test_f2_a_round_trip_that_restores_the_holding_still_makes_the_preview_stale(http, temp_db):
    book = older_book(temp_db)
    with paper.transaction(temp_db) as c:                             # cost equals the price, so nothing else changes
        c.execute("UPDATE paper_positions SET cost_basis='1100' WHERE account_id=? AND symbol='AAPL'", (book,))
    preview_id = preview(http, book, "append", "NVDA,1,60,60\n").json()["preview_id"]
    assert manual(temp_db, book, "AAPL", "buy", 2)["status"] == "filled"
    assert manual(temp_db, book, "AAPL", "sell", 2)["status"] == "filled"
    stale = apply(http, book, preview_id)
    assert stale.status_code == 409 and "changed" in stale.json()["detail"]


@pytest.mark.parametrize("anchor", ["creation", "file", "none"])
def test_f3_a_cost_only_update_never_reprices(http, temp_db, anchor):
    if anchor == "none":                                              # a holding with no price from any source
        book = "live"
        with paper.transaction(temp_db) as c:
            c.execute("UPDATE paper_accounts SET symbol='AAPL',shares=10,cost_basis='900' WHERE id='live'")
    else:
        book = make_book(temp_db)
        if anchor == "file":
            run_import(http, book, "update", "AAPL,20,120,2000\n")
    shares = 20 if anchor == "file" else 10
    before, adjusted = summary(temp_db, book), len(table(temp_db, "portfolio_adjustments"))
    with paper.transaction(temp_db) as c:
        assert standing._ensure_day(c, book, Clock.current)
        day = standing._read_day(c, book, standing._day(Clock.current))
    shown, _ = run_import(http, book, "update", f"AAPL,{shares},150,950\n")
    [row] = shown["rows"]["modified"]
    assert Decimal(row["flow"]) == 0 and row["after"]["value"] == row["before"]["value"]
    assert row["price_source"] == ("basis" if anchor == "none" else "import")
    after = summary(temp_db, book)
    for key in ("value", "import_flow", "gain_loss", "total_contributed"):
        assert Decimal(after[key]) == Decimal(before[key]), key
    assert {d["symbol"]: Decimal(d["basis"]) for d in after["position_details"]}["AAPL"] == 950
    assert len(table(temp_db, "portfolio_adjustments")) == adjusted + 1
    with paper.transaction(temp_db) as c:
        assert standing._net_equity(c, book, Clock.current, day) == Decimal(day["baseline"])


@pytest.mark.parametrize("file_price", [150, 50])
def test_f4_a_fill_on_an_old_quote_leaves_the_import_price(http, temp_db, file_price):
    """Shares bought after the import count at what they cost, so the fill itself is neither a gain nor a loss."""
    book = before_the_open(temp_db)
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_accounts SET cash='5000' WHERE id=?", (book,))
        c.execute("UPDATE paper_portfolios SET starting_cash='5000' WHERE id=?", (book,))
        assert standing._ensure_day(c, book, Clock.current)
        day = standing._read_day(c, book, standing._day(Clock.current))
    run_import(http, book, "update", f"AAPL,20,{file_price},2400\n")
    before = summary(temp_db, book)

    def net():
        with paper.transaction(temp_db) as c:
            return standing._net_equity(c, book, Clock.current, day)

    assert net() == Decimal(day["baseline"])
    Clock.current += timedelta(seconds=1)
    assert manual(temp_db, book, "AAPL", "buy", 10)["status"] == "filled"         # at Monday's $100
    assert net() == Decimal(day["baseline"])
    after = summary(temp_db, book)
    assert Decimal(after["value"]) == Decimal(before["value"]) and after["gain_loss"] == before["gain_loss"]
    Clock.current += timedelta(seconds=1)
    manual(temp_db, book, "AAPL", "close", None)
    Clock.current += timedelta(seconds=1)
    manual(temp_db, book, "AAPL", "buy", 5)                           # nothing imported is left to price
    with paper.transaction(temp_db) as c:
        assert standing.holding_value(c, book, "AAPL", 5, "500") == (500, 500)
    assert {d["symbol"]: Decimal(d["value"]) for d in summary(temp_db, book)["position_details"]}["AAPL"] == 500


def test_f4_same_instant_events_keep_their_commit_order(http, temp_db):
    book = older_book(temp_db)                                        # the clock is frozen from here on
    with paper.transaction(temp_db) as c:
        assert standing._ensure_day(c, book, Clock.current)
        day = standing._read_day(c, book, standing._day(Clock.current))
    run_import(http, book, "append", "NVDA,10,60,500\n")
    with paper.transaction(temp_db) as c:
        assert standing._net_equity(c, book, Clock.current, day) == Decimal(day["baseline"])
    manual(temp_db, book, "AAPL", "close", None)
    run_import(http, book, "append", "AAPL,3,110,300\n")              # after a fill in the same microsecond
    with closing(sqlite3.connect(temp_db)) as c:
        c.row_factory = sqlite3.Row
        later = paper.stamp(Clock.current + timedelta(minutes=1))
        assert decisions._historical_account(c, "AAPL", book, later, 10**9, 10**9)["shares"] == 3
        times = [row[0] for row in c.execute("SELECT applied_at FROM import_batches ORDER BY rowid")]
        assert times == sorted(set(times))
        c.execute("UPDATE portfolio_adjustments SET applied_at='2026-12-22T16:00:00.000000+00:00', price=id")
        assert c.execute("SELECT count(*) FROM portfolio_adjustments").fetchone()[0] == 2
        c.execute("UPDATE portfolio_adjustments SET symbol='AAPL'")
        newest = c.execute("SELECT max(id) FROM portfolio_adjustments").fetchone()[0]
        assert paper.imported_mark(c, book, "AAPL")["price"] == str(newest)


# ------------------------------------------------------------------ Round 5: import prices end with the holding

def cash_book(db, rows="AAPL,10,100,900\nMSFT,5,200,1100\n", cash=10_000):
    """Tuesday 08:00 ET with Monday closes AAPL $100 and MSFT $200 as the only stored prices."""
    for symbol, price in (("AAPL", 100), ("MSFT", 200)):
        trade(db, symbol, price, datetime(2026, 12, 21, 20, 59, tzinfo=UTC))
    Clock.current = datetime(2026, 12, 22, 13, 0, tzinfo=UTC)
    return make_book(db, rows=rows, cash=cash)


def tick():
    Clock.current += timedelta(seconds=1)


def aapl(db, book):
    [row] = [d for d in summary(db, book)["position_details"] if d["symbol"] == "AAPL"]
    return tuple(Decimal(row[key]) for key in ("price", "value", "gain"))


def engine_value(db, book, shares):
    with paper.transaction(db) as c:
        return standing.holding_value(c, book, "AAPL", shares, str(shares * 100))[1]


@pytest.mark.parametrize("file_price, bought", [(150, 15), (50, 10), (None, 15)])
def test_n1_a_replace_that_removes_a_holding_ends_its_import_price(http, temp_db, file_price, bought):
    """The reviewer's sequence. Without a file price the holding is still priced by the import that created it."""
    book = cash_book(temp_db, "AAPL,10,150,900\nMSFT,5,200,1100\n")
    if file_price:
        run_import(http, book, "update", f"AAPL,20,{file_price},2400\n")
    tick()
    manual(temp_db, book, "AAPL", "buy", bought)
    tick()
    run_import(http, book, "replace", "MSFT,5,200,1100\n", "Imported")
    removed = summary(temp_db, book)
    tick()
    manual(temp_db, book, "AAPL", "buy", 5)
    assert aapl(temp_db, book) == (100, 500, 0) and engine_value(temp_db, book, 5) == 500
    after = summary(temp_db, book)
    assert Decimal(after["value"]) == Decimal(removed["value"])
    assert Decimal(after["gain_loss"]) == Decimal(removed["gain_loss"])
    tick()
    shown, _ = run_import(http, book, "replace", "MSFT,5,200,1100\n", "Imported")      # its value feeds the next flow
    assert Decimal(shown["rows"]["removed"][0]["flow"]) == -500


def test_n1_a_removal_at_a_market_price_also_ends_an_earlier_file_price(http, temp_db):
    book = cash_book(temp_db)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    tick()
    trade(temp_db, "AAPL", 120, Clock.current)
    tick()
    run_import(http, book, "replace", "MSFT,5,200,1100\n", "Imported")
    tick()
    manual(temp_db, book, "AAPL", "buy", 5)
    assert aapl(temp_db, book) == (120, 600, 0) and engine_value(temp_db, book, 5) == 600


def test_n1_an_update_cannot_set_zero_shares(http, temp_db):
    book = cash_book(temp_db)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    shown = preview(http, book, "update", "AAPL,0,150,0\n").json()
    assert symbols(shown, "rejected") == ["AAPL"] and not shown["can_apply"]
    assert apply(http, book, shown["preview_id"]).status_code == 409
    assert aapl(temp_db, book)[:2] == (150, 3000)


@pytest.mark.parametrize("anchor", ["creation", "file"])
@pytest.mark.parametrize("again", [5, 10, 20])
def test_selling_to_zero_ends_the_import_price(http, temp_db, anchor, again):
    book = cash_book(temp_db, "AAPL,10,150,900\nMSFT,5,200,1100\n")
    if anchor == "file":
        run_import(http, book, "update", "AAPL,20,150,2400\n")
    tick()
    manual(temp_db, book, "AAPL", "close", None)
    sold = summary(temp_db, book)
    tick()
    manual(temp_db, book, "AAPL", "buy", again)                       # also as many shares as were imported
    assert aapl(temp_db, book) == (100, 100 * again, 0)
    after = summary(temp_db, book)
    assert Decimal(after["gain_loss"]) == Decimal(sold["gain_loss"])
    assert Decimal(after["value"]) == Decimal(sold["value"])


def test_buying_more_of_a_holding_imported_at_creation_is_no_gain(http, temp_db):
    book = cash_book(temp_db, "AAPL,10,150,900\nMSFT,5,200,1100\n")
    before = summary(temp_db, book)
    tick()
    manual(temp_db, book, "AAPL", "buy", 10)
    after = summary(temp_db, book)
    assert Decimal(after["value"]) == Decimal(before["value"]) and aapl(temp_db, book)[1] == 2500


@pytest.mark.parametrize("ending", ["sell", "replace", "buy more"])
@pytest.mark.parametrize("anchor", ["creation", "file"])
def test_the_next_days_reference_ends_with_the_holding(http, temp_db, anchor, ending):
    """Tuesday has no regular print for AAPL, so Wednesday starts from Tuesday's last value: flat prices, no change."""
    book = cash_book(temp_db, "AAPL,10,150,900\nMSFT,5,200,1100\n")
    if anchor == "file":
        run_import(http, book, "update", "AAPL,20,150,2400\n")
    tick()
    if ending == "sell":
        manual(temp_db, book, "AAPL", "close", None)
    elif ending == "replace":
        run_import(http, book, "replace", "MSFT,5,200,1100\n", "Imported")
    tick()
    manual(temp_db, book, "AAPL", "buy", 5)
    value = aapl(temp_db, book)[1]
    trade(temp_db, "MSFT", 200, datetime(2026, 12, 22, 20, 59, tzinfo=UTC))
    price = 100 if ending != "buy more" else 150
    next_day(temp_db, {"AAPL": price, "MSFT": 200})
    after = summary(temp_db, book)
    assert not after["since_import"]
    assert Decimal(after["day_change"]) == aapl(temp_db, book)[1] - value


def test_deleting_another_portfolio_does_not_hide_later_fills(http, temp_db):
    """SQLite reuses the ids of deleted orders, so the marker of the latest order must be this portfolio's own."""
    book, other = cash_book(temp_db), make_book(temp_db, "Other", cash=10_000)
    for _ in range(3):
        tick()
        manual(temp_db, other, "AAPL", "buy", 1)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    workspace.delete_portfolio(temp_db, PROFILE, other)
    before = summary(temp_db, book)
    tick()
    manual(temp_db, book, "AAPL", "buy", 10)
    assert table(temp_db, "paper_orders")[-1][0] <= 3                 # an id the deleted portfolio had used
    assert Decimal(summary(temp_db, book)["value"]) == Decimal(before["value"])
    assert engine_value(temp_db, book, 30) == 20 * 150 + 10 * 100


def test_deleting_a_portfolio_leaves_no_import_price_behind(http, temp_db):
    book = cash_book(temp_db)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    tick()
    manual(temp_db, book, "AAPL", "buy", 10)
    workspace.delete_portfolio(temp_db, PROFILE, book)
    with closing(sqlite3.connect(temp_db)) as c:
        for name, column in (("import_batches", "book"), ("portfolio_adjustments", "book"),
                             ("opening_positions", "book"), ("scanner_last_fill", "book")):
            assert c.execute(f"SELECT count(*) FROM {name} WHERE {column}=?", (book,)).fetchone() == (0,), name
    again = cash_book(temp_db)
    assert aapl(temp_db, again)[:2] == (100, 1000)


def test_n2_a_price_that_rounds_to_zero_is_rejected(http, temp_db):
    head = "Symbol,Quantity,Value $,Cost Basis\n"
    shown = preview(http, "live", "append", "PENNY,100000,0.00001,100\nCENT,100000,0.001,100\n", head=head).json()
    assert [(r["symbol"], r["reason"]) for r in shown["rows"]["rejected"]] == [("PENNY", "Price must be above zero")]
    assert Decimal(shown["rows"]["added"][0]["after"]["price"]) == Decimal("0.00000001")


# ---------------------------------------------------------------------------- Round 6: cost-only edits and the clock

@pytest.mark.parametrize("case, flat", [("creation above", 100), ("creation below", 100),
                                        ("creation, more bought", 100), ("file", 150), ("file, more bought", 110),
                                        ("market print", 110), ("newer bar", 100), ("creation, never traded", 90),
                                        ("unpriced", 90)])
def test_n3_a_cost_only_update_leaves_the_loss_limit_alone(http, temp_db, case, flat):
    """``flat`` is the AAPL price the loss limit already uses, so a first trade at it is no gain and no loss."""
    if "traded" in case or case == "unpriced":
        Clock.current = datetime(2026, 12, 22, 13, 0, tzinfo=UTC)
        trade(temp_db, "MSFT", 200, datetime(2026, 12, 21, 20, 59, tzinfo=UTC))
        book = make_book(temp_db, rows="AAPL,10,150,900\nMSFT,5,200,1100\n", cash=5000)
        if case == "unpriced":                                        # neither a price nor an import price
            with paper.transaction(temp_db) as c:
                c.execute("DELETE FROM opening_positions WHERE book=? AND symbol='AAPL'", (book,))
    else:
        book = cash_book(temp_db, f"AAPL,10,{50 if 'below' in case else 150},900\nMSFT,5,200,1100\n", cash=5000)
    shares = 10
    if case.startswith("file"):
        run_import(http, book, "update", "AAPL,5,150,900\n")
        shares = 5
    if "more bought" in case:                                         # 5 at $150 and 20 at $100 average $110
        tick()
        manual(temp_db, book, "AAPL", "buy", 20)
        shares += 20
    if case == "market print":
        tick()
        trade(temp_db, "AAPL", 110, Clock.current)
        tick()
        assert aapl(temp_db, book)[0] == 110
    if case == "newer bar":                                           # the display uses it, the loss limit does not
        Clock.current += timedelta(minutes=5)
        with paper.transaction(temp_db) as c:
            c.execute("""INSERT INTO webull_bars(symbol, minute, acquired, session, close, origin)
                         VALUES ('AAPL','2026-12-22T13:02:00Z','2026-12-22T13:03:00Z','PRE',130,'test')""")
        assert aapl(temp_db, book)[0] == 130
    tick()

    def observed(price=None):
        tick()
        if price:
            trade(temp_db, "AAPL", price, Clock.current)
            tick()
        with paper.transaction(temp_db) as c:
            reason = standing.observe(c, {"id": "none", "book": book}, Clock.current)
            return reason, Decimal(standing._read_day(c, book, standing._day(Clock.current))["equity"])

    with paper.transaction(temp_db) as c:
        assert standing._ensure_day(c, book, Clock.current)
        baseline = Decimal(standing._read_day(c, book, standing._day(Clock.current))["baseline"])
    shown = (90, 900) if case == "unpriced" else aapl(temp_db, book)
    for basis in (950, 975):                                          # the second edit starts from the first one's row
        tick()
        preview_row, _ = run_import(http, book, "update", f"AAPL,{shares},155,{basis}\n")
        assert Decimal(preview_row["rows"]["modified"][0]["flow"]) == 0
        assert aapl(temp_db, book)[:2] == shown[:2]
        with closing(sqlite3.connect(temp_db)) as c:
            [moved] = c.execute("SELECT equity_value FROM portfolio_adjustments ORDER BY id DESC").fetchone()
        assert Decimal(moved) == 0
        assert observed() == (None, baseline)
    assert observed(flat) == (None, baseline)
    assert observed(flat - 40)[0] == standing.LIMIT_REASON            # a real loss still blocks


def test_n4_an_import_after_a_clock_step_back_counts_every_earlier_fill(http, temp_db):
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=10)
    manual(temp_db, book, "MSFT", "buy", 1)
    Clock.current -= timedelta(seconds=5)
    manual(temp_db, book, "AAPL", "buy", 10)
    run_import(http, book, "update", "AAPL,25,150,3000\n")
    assert aapl(temp_db, book)[:2] == (150, 3750) and engine_value(temp_db, book, 25) == 3750


# ---------------------------------------------------------------------------- Round 7

@pytest.mark.parametrize("steps", [[("import", 1), ("buy", -5)], [("buy", 10), ("import", 1), ("buy", -5)],
                                   [("import", 1), ("buy", 5), ("sell", -3)], [("buy", 10), ("import", -5)],
                                   [("import", 1), ("buy", -5), ("import", 1)], [("two orders", 1), ("import", 1)]])
def test_a_clock_step_back_does_not_count_an_import_twice_the_next_day(http, temp_db, steps):
    """Each step moves the clock first. Wednesday opens at Tuesday's prices, so the day's change is zero."""
    book, shares = cash_book(temp_db), 10
    Clock.current += timedelta(seconds=30)
    for step, seconds in steps:
        Clock.current += timedelta(seconds=seconds)
        if step == "import":
            shares += 7
            run_import(http, book, "update", f"AAPL,{shares},150,2400\n")
        elif step == "two orders":                                    # the older order fills last
            with paper.transaction(temp_db) as c:
                orders = [paper.submit_order(c, book, "AAPL", "buy", uuid4().hex, n, None) for n in (2, 3)]
                for order in reversed(orders):
                    tick()
                    paper.fill_manual(c, book, "AAPL", order, None, paper._last_trade(c, "AAPL")["id"])
            shares += 5
        else:
            manual(temp_db, book, "AAPL", step, 4)
            shares += 4 if step == "buy" else -4
    assert held(temp_db, book)["AAPL"] == shares
    for symbol, price in (("AAPL", 150), ("MSFT", 200)):
        trade(temp_db, symbol, price, datetime(2026, 12, 22, 20, 59, tzinfo=UTC))
    next_day(temp_db, {"AAPL": 150, "MSFT": 200})
    assert Decimal(summary(temp_db, book)["day_change"]) == 0


def test_the_engine_still_reads_only_pending_orders(temp_db):
    """The index of all orders is in id order, which tempts SQLite away from the small index of pending ones."""
    insert = """INSERT INTO paper_orders(account_id,request_id,symbol,action,side,quantity,submitted_at,after_id,status)
                VALUES ('live',?,'AAPL','buy','buy',1,'2026-12-22T13:00:00',0,?)"""

    def read(c):
        steps = []
        c.set_progress_handler(lambda: steps.append(1), 1)
        found = [row["id"] for row in c.execute(paper.PENDING_ORDERS, ("live",))]
        c.set_progress_handler(None, 1)
        return found, len(steps)

    with paper.transaction(temp_db) as c:
        plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + paper.PENDING_ORDERS, ("live",))]
        assert any("scanner_pending_orders (account_id=?)" in line for line in plan)
        assert not any("SCAN" in line or "paper_orders_account" in line for line in plan), plan
        c.executemany(insert, [("a", "pending"), ("b", "rejected"), ("c", "pending")])
        few = read(c)
        c.executemany(insert, [(str(n), "rejected") for n in range(2000)])
        found, steps = read(c)                                        # no more work with 2,000 finished orders more
        assert few[0] == found == [1, 3] and steps <= few[1]
        c.execute("DROP INDEX scanner_pending_orders")                # slower without it, but never an error
        assert read(c)[0] == [1, 3]


def test_the_newest_order_of_a_portfolio_is_one_index_seek(temp_db):
    """The import reads it inside its write transaction, so the cost must not grow with the order history."""
    def cost(c):
        steps = []
        c.set_progress_handler(lambda: steps.append(1), 1)
        found = c.execute(imports.NEWEST_ORDER, ("live",)).fetchone()[0]
        c.set_progress_handler(None, 1)
        return found, len(steps)

    insert = """INSERT INTO paper_orders(account_id,request_id,symbol,action,side,quantity,submitted_at,after_id,status)
                VALUES ('live',?,'AAPL','buy','buy',1,?,0,'rejected')"""
    with paper.transaction(temp_db) as c:
        plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + imports.NEWEST_ORDER, ("live",))]
        assert plan == ["SEARCH paper_orders USING COVERING INDEX paper_orders_account_id (account_id=?)"]
        assert cost(c)[0] == 0
        c.execute(insert, ("first", "2026-12-22T13:00:00"))
        few = cost(c)
        c.executemany(insert, [(str(n), f"2026-12-22T12:00:{n:06d}") for n in range(2000)])
        many = cost(c)
    assert (few[0], many[0]) == (1, 2001) and many[1] == few[1]


# ---------------------------------------------------------------------------- Round 8: fills replay in recorded order

def older_order_last(db, book, first, last):
    """Two AAPL orders of 10 shares wait together, and the one with the higher id fills first."""
    with paper.transaction(db) as c:
        older, newer = (paper.submit_order(c, book, "AAPL", side, uuid4().hex, 10, None) for side in (last, first))
        for order in (newer, older):
            tick()
            paper.fill_manual(c, book, "AAPL", order, None, paper._last_trade(c, "AAPL")["id"])


def buy_then_sell(db, book, order):
    """Buy 10 and sell 10 AAPL at $100. The clock steps back between them, or the sale is the older order."""
    if order == "older order fills last":
        return older_order_last(db, book, "buy", "sell")
    for side, seconds in (("buy", 10), ("sell", 5 if order == "clock runs on" else -5)):
        Clock.current += timedelta(seconds=seconds)
        assert manual(db, book, "AAPL", side, 10)["status"] == "filled"


sequences = pytest.mark.parametrize("order", ["clock runs on", "clock steps back", "older order fills last"])


@sequences
def test_an_imported_holding_is_valued_in_the_order_it_traded(http, temp_db, order):
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=30)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    buy_then_sell(temp_db, book, order)                               # (20 * 150 + 10 * 100) * 20 / 30
    assert round(aapl(temp_db, book)[1], 2) == round(engine_value(temp_db, book, 20), 2) == Decimal("2666.67")


@sequences
def test_closed_gains_use_the_order_the_holding_traded(http, temp_db, order):
    book = cash_book(temp_db)                                         # 10 shares that cost $900
    Clock.current += timedelta(seconds=30)
    buy_then_sell(temp_db, book, order)
    [closed] = paper.closed_positions(temp_db, book, "all", now=Clock.current)["items"]
    assert Decimal(closed["gain"]) == 1000 - 950


@pytest.mark.parametrize("seconds", [5, -5])
def test_a_sale_after_an_import_uses_the_imported_cost(http, temp_db, seconds):
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=30)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    Clock.current += timedelta(seconds=seconds)
    manual(temp_db, book, "AAPL", "sell", 10)
    [closed] = paper.closed_positions(temp_db, book, "all", now=Clock.current)["items"]
    assert Decimal(closed["gain"]) == 1000 - 1200


@pytest.mark.parametrize("sold", ["2026-12-22T13:00:09+00:00", "2026-12-22T12:59:00+00:00"])
def test_closed_option_gains_use_the_order_the_tickets_filled(temp_db, sold):
    book = make_book(temp_db)
    with paper.transaction(temp_db) as c:
        for key, side, price, at in (("a", "BUY", "2", "2026-12-22T13:00:00+00:00"),
                                     ("b", "BUY", "4", "2026-12-22T13:00:05+00:00"), ("c", "SELL", "4", sold)):
            c.execute("INSERT INTO tickets VALUES (?,?,'SPY261222C00500000',?,1,?,'filled',?,NULL)",
                      (key, book, side, price, at))
    [closed] = paper.closed_positions(temp_db, book, "all", now=Clock.current)["items"]
    assert Decimal(closed["gain"]) == 400 - 300


def frozen(db, book):
    with closing(sqlite3.connect(db)) as c:
        return decisions._historical_account(c, "AAPL", book, paper.stamp(Clock.current + timedelta(hours=1)),
                                             10**9, 10**9)


@sequences
def test_a_frozen_account_holds_what_the_last_fill_left(http, temp_db, order):
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=30)
    buy_then_sell(temp_db, book, order)
    with paper.transaction(temp_db) as c:
        cash = paper._account(c, book)["cash"]
    account = frozen(temp_db, book)
    assert account["shares"] == 10 and Decimal(account["cash"]) == Decimal(cash)


@pytest.mark.parametrize("seconds", [5, -5])
def test_a_frozen_account_counts_an_import_once(http, temp_db, seconds):
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=30)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    assert frozen(temp_db, book)["shares"] == 20
    Clock.current += timedelta(seconds=seconds)
    manual(temp_db, book, "AAPL", "buy", 5)
    assert frozen(temp_db, book)["shares"] == 25


@pytest.mark.parametrize("seconds", [5, -5])
def test_profit_rows_price_other_holdings_at_their_latest_fill(http, temp_db, seconds):
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=30)
    run_import(http, book, "update", "AAPL,20,150,2400\n")
    Clock.current += timedelta(seconds=seconds)
    manual(temp_db, book, "AAPL", "buy", 5)                           # 25 shares, cost $2,900, last at $100
    tick()
    manual(temp_db, book, "MSFT", "buy", 1)                           # 6 shares, cost $1,300, last at $200
    with closing(sqlite3.connect(temp_db)) as c:
        [unrealized] = c.execute("SELECT unrealized FROM paper_pnl ORDER BY id DESC").fetchone()
    assert Decimal(unrealized) == (2500 - 2900) + (1200 - 1300)


# ---------------------------------------------------------------------------- Round 9: bulk close and deposits

def ai_orders(db, book, *ids):
    """Link filled orders to a stopped AI run, as its own fills are."""
    with paper.transaction(db) as c:
        c.execute("""INSERT OR IGNORE INTO paper_automation_runs
            (id,book,symbol,interval,strategy,short_window,long_window,started_at,enabled,test_mode)
            VALUES ('ai',?,'AAPL','5m','openai',1,2,'2026-12-22T13:00:00',0,0)""", (book,))
        for key in ids:
            c.execute("""INSERT INTO paper_automation_jobs
                (id,run_id,book,symbol,interval,strategy,candle,cutoff,order_id,status)
                VALUES (?,'ai',?,'AAPL','5m','openai',?,'2026-12-22T13:00:00',?,'filled')""",
                      (f"job-{key}", book, str(key), key))


@sequences
def test_bulk_close_sells_only_what_the_automation_still_owns(http, temp_db, order):
    """The owner holds 10 shares. The AI run bought 10 and sold 4 of them, so 6 of the 16 are its own."""
    book = cash_book(temp_db)
    Clock.current += timedelta(seconds=30)
    if order == "older order fills last":
        with paper.transaction(temp_db) as c:
            sale, buy = (paper.submit_order(c, book, "AAPL", side, uuid4().hex, n, None)
                         for side, n in (("sell", 4), ("buy", 10)))
            for item in (buy, sale):
                tick()
                paper.fill_manual(c, book, "AAPL", item, None, paper._last_trade(c, "AAPL")["id"])
    else:
        buy = manual(temp_db, book, "AAPL", "buy", 10)
        Clock.current += timedelta(seconds=5 if order == "clock runs on" else -5)
        sale = manual(temp_db, book, "AAPL", "sell", 4)
    ai_orders(temp_db, book, buy["id"], sale["id"])
    planned = liquidation.preview(temp_db, book)
    assert planned == [dict(code="AAPL", qty=6, option=False)]
    assert liquidation.close(temp_db, book, planned) == ["AAPL pending (sells at the next regular open)"]     # 8 AM ET
    with paper.transaction(temp_db) as c:
        [closing_order] = c.execute(paper.PENDING_ORDERS, (book,)).fetchall()
        paper.fill_manual(c, book, "AAPL", closing_order, None, paper._last_trade(c, "AAPL")["id"])
    assert held(temp_db, book)["AAPL"] == 10 and liquidation.preview(temp_db, book) == []


@pytest.mark.parametrize("sold", ["2026-12-22T13:00:09+00:00", "2026-12-22T12:59:00+00:00"])
def test_bulk_close_counts_option_tickets_in_the_order_they_filled(temp_db, sold):
    book, code = make_book(temp_db), "SPY261222C00500000"
    with paper.transaction(temp_db) as c:
        for key, side, qty, at, job in (("a", "BUY", 2, "2026-12-22T12:58:00+00:00", None),
                                        ("b", "BUY", 3, "2026-12-22T13:00:00+00:00", "job"),
                                        ("c", "SELL", 1, sold, None)):
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,'2','filled',?,?)", (key, book, code, side, qty, at, job))
        c.execute("INSERT INTO contracts(book,code,qty,basis,mark,seen) VALUES (?,?,4,'800','2',?)", (book, code, sold))
    assert liquidation.preview(temp_db, book) == [dict(code=code, qty=2, option=True)]


@pytest.mark.parametrize("events", [[("day", 30), ("deposit", 5)], [("day", 30), ("deposit", -5)],
                                    [("deposit", 30), ("day", 5)], [("deposit", 30), ("day", -5)],
                                    [("day", 30), ("deposit", 10), ("observe", -5)],
                                    [("day", 30), ("deposit", -5), ("deposit", -5)]])
def test_a_deposit_is_never_a_gain_or_a_loss(http, temp_db, events):
    """Each event moves the clock first. ``observe`` is a pass whose clock is older than the deposit it can see."""
    book = cash_book(temp_db)
    for event, seconds in events:
        Clock.current += timedelta(seconds=seconds)
        if event == "deposit":
            workspace.add_contribution(temp_db, PROFILE, book, workspace.Contribution(request_id=uuid4(), amount=5000))
        elif event == "day":
            with paper.transaction(temp_db) as c:
                assert standing._ensure_day(c, book, Clock.current)

    def observed():
        with paper.transaction(temp_db) as c:
            reason = standing.observe(c, {"id": "none", "book": book}, Clock.current)
            day = standing._read_day(c, book, standing._day(Clock.current))
            return reason, Decimal(day["equity"]) - Decimal(day["baseline"])

    assert observed() == (None, 0)
    Clock.current += timedelta(minutes=1)
    assert observed() == (None, 0)
    trade(temp_db, "AAPL", 50, Clock.current)
    tick()
    assert observed() == (standing.LIMIT_REASON, -500)                # a real loss still blocks


# ---------------------------------------------------------------------------- Round 10: a clock behind the market

@pytest.mark.parametrize("ahead", [0, 50, 1500])
@pytest.mark.parametrize("case", ["new holding", "resized holding", "newer bar"])
def test_a_trade_the_clock_has_not_reached_is_no_loss(http, temp_db, case, ahead):
    """The latest AAPL or NVDA trade is ``ahead`` milliseconds after this computer's clock when the import runs."""
    book, symbol, expected = cash_book(temp_db), "NVDA" if case == "new holding" else "AAPL", 100
    traded = datetime(2026, 12, 22, 13, 5, tzinfo=UTC)
    if case == "newer bar":                                           # it ends one millisecond after the trade
        traded, expected = traded - timedelta(milliseconds=1), 130
        with paper.transaction(temp_db) as c:
            c.execute("""INSERT INTO webull_bars(symbol, minute, acquired, session, close, origin)
                         VALUES ('AAPL','2026-12-22T13:04:00Z','2026-12-22T13:05:00Z','PRE',130,'test')""")
    Clock.current = traded - timedelta(milliseconds=ahead)
    with paper.transaction(temp_db) as c:
        assert standing._ensure_day(c, book, Clock.current)
        baseline = Decimal(standing._read_day(c, book, standing._day(Clock.current))["baseline"])
    trade(temp_db, symbol, 100, traded)
    shown, _ = run_import(http, book, "append" if case == "new holding" else "update", f"{symbol},20,150,2400\n")
    [row] = shown["rows"]["added" if case == "new holding" else "modified"]
    assert row["price_source"] == "session mark" and Decimal(row["after"]["price"]) == expected

    def observed():
        with paper.transaction(temp_db) as c:
            reason = standing.observe(c, {"id": "none", "book": book}, Clock.current)
            return reason, Decimal(standing._read_day(c, book, standing._day(Clock.current))["equity"]) - baseline

    assert observed() == (None, 0)
    Clock.current = traded + timedelta(milliseconds=1)
    trade(temp_db, symbol, expected, Clock.current)                   # the first later print, at the same price
    assert observed() == (None, 0)
    Clock.current += timedelta(milliseconds=1)
    trade(temp_db, symbol, expected - 20, Clock.current)
    assert observed() == (standing.LIMIT_REASON, -400)                # a real loss still blocks at once


# ---------------------------------------------------------------------------- guards

def test_linked_portfolios_are_refused(http, temp_db):
    book = make_book(temp_db)
    shown = preview(http, book, "append", "NVDA,3,50,120\n").json()["preview_id"]
    with paper.transaction(temp_db) as c:
        c.execute("INSERT INTO sandbox_book VALUES (?,'fp','{}')", (book,))
    assert preview(http, book, "append", "NVDA,3,50,120\n").status_code == 409
    refused = apply(http, book, shown)
    assert refused.status_code == 409 and "Webull" in refused.json()["detail"]


def guard(db, book, kind):
    with paper.transaction(db) as c:
        if kind == "order":
            paper.submit_order(c, book, "AAPL", "buy", uuid4().hex, 1, None, order_type="limit", trigger_price="1")
        elif kind == "ticket":
            c.execute("INSERT INTO tickets (id,book,code,side,qty,price,status,submitted) VALUES "
                      "('t',?,'AAPL261224C00100000','BUY',1,'1','submitted','2026-12-22T15:00:00+00:00')", (book,))


@pytest.mark.parametrize("kind", ["order", "ticket"])
def test_working_orders_and_tickets_protect_their_symbol(http, temp_db, kind):
    book = make_book(temp_db)
    early = preview(http, book, "update", "AAPL,11,100,900\nNVDA,3,50,120\n").json()
    assert early["can_apply"]
    guard(temp_db, book, kind)
    refused = apply(http, book, early["preview_id"])                          # placed after the preview
    assert refused.status_code == 409 and "AAPL" in refused.json()["detail"]
    shown = preview(http, book, "update", "AAPL,11,100,900\nNVDA,3,50,120\n").json()
    assert symbols(shown, "rejected") == ["AAPL"] and symbols(shown, "added") == ["NVDA"]
    replace = preview(http, book, "replace", "NVDA,3,50,120\n").json()
    assert not replace["can_apply"] and "AAPL" in " ".join(replace["blockers"])
    assert apply(http, book, replace["preview_id"], "Imported").status_code == 409
    assert held(temp_db, book) == {"AAPL": 10, "MSFT": 5}


def test_replace_needs_a_paused_run_and_leaves_managed_positions(http, temp_db):
    from backend import run_pause
    book = make_book(temp_db)
    run_id = pa.start_automation(temp_db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book=book, mode="sma"))["run"]["id"]
    with paper.transaction(temp_db) as c:
        plan = json.dumps({"side": "long", "entry_price": 90, "stop_loss": 80})
        c.execute("""INSERT INTO automation_positions (id,run,book,symbol,code,instrument,venue,quantity,entry_price,
                     exit_plan,created_at,status) VALUES ('p',?,?,'AAPL','AAPL','stock','local',10,'90',?,
                     '2026-12-22T15:00:00Z','open')""", (run_id, book, plan))
    managed = table(temp_db, "automation_positions")
    blocked = preview(http, book, "replace", "NVDA,3,50,120\n").json()
    assert not blocked["can_apply"] and "Pause" in blocked["blockers"][0]
    assert apply(http, book, blocked["preview_id"], "Imported").status_code == 409
    update = preview(http, book, "update", "AAPL,11,100,900\n").json()
    assert symbols(update, "rejected") == ["AAPL"] and "automation" in update["rows"]["rejected"][0]["reason"]
    run_import(http, book, "append", "AMD,1,30,20\n")                         # append does not need a pause
    run_pause.pause(temp_db, run_id)
    ready = preview(http, book, "replace", "AAPL,99,100,900\nNVDA,3,50,120\n").json()
    assert ready["can_apply"] and symbols(ready, "rejected") == ["AAPL"]
    shown, _ = run_import(http, book, "replace", "NVDA,3,50,120\n", "Imported")
    assert sorted(symbols(shown, "removed")) == ["AMD", "MSFT"]
    assert symbols(shown, "unchanged") == ["AAPL"] and "automation" in shown["rows"]["unchanged"][0]["reason"]
    assert held(temp_db, book) == {"AAPL": 10, "NVDA": 3}
    assert table(temp_db, "automation_positions") == managed and not table(temp_db, "paper_orders")


def test_f5_a_managed_symbol_with_a_working_order_shows_both_reasons(http, temp_db):
    from backend import run_pause
    book = make_book(temp_db)
    run_id = pa.start_automation(temp_db, pa.AutomationStart(legacy_mode=True, symbol="AAPL", book=book, mode="sma"))["run"]["id"]
    with paper.transaction(temp_db) as c:
        plan = json.dumps({"side": "long", "entry_price": 90, "stop_loss": 80})
        c.execute("""INSERT INTO automation_positions (id,run,book,symbol,code,instrument,venue,quantity,entry_price,
                     exit_plan,created_at,status) VALUES ('p',?,?,'AAPL','AAPL','stock','local',10,'90',?,
                     '2026-12-22T15:00:00Z','open')""", (run_id, book, plan))
    run_pause.pause(temp_db, run_id)
    guard(temp_db, book, "order")
    shown = preview(http, book, "replace", "AAPL,99,100,900\nNVDA,3,50,120\n").json()
    reason = shown["rows"]["rejected"][0]["reason"]
    assert "automation" in reason and "working order" in reason
    assert not shown["can_apply"] and "working order" in shown["blockers"][0]
    # Not listed in the file: automation keeps it either way, so it does not block the rest.
    kept = preview(http, book, "replace", "NVDA,3,50,120\n").json()
    assert kept["can_apply"] and "working order" in kept["rows"]["unchanged"][0]["reason"]


def test_f6_import_tables_reject_impossible_rows(http, temp_db):
    book, key = make_book(temp_db), make_list(http, "SPY")
    batch = "INSERT INTO import_batches VALUES (?,?,?,'append','0',?,?,?,?,?,'2026-12-22T16:00:00+00:00',?)"
    for place in range(5):
        counts = [0] * 5
        counts[place] = -1
        with pytest.raises(sqlite3.IntegrityError), paper.transaction(temp_db) as c:
            c.execute(batch, ("b", book, None, *counts, PROFILE))
    with paper.transaction(temp_db) as c:
        c.execute(batch, ("mine", book, None, *[0] * 5, PROFILE))
        c.execute(batch, ("list", None, key, *[0] * 5, PROFILE))
    names = "book,batch,symbol,quantity,price,value,basis,source,equity_value,last_order,applied_at"
    row = f"INSERT INTO portfolio_adjustments ({names}) VALUES (?,?,'SPY',1,'1','1','1','mark','1',0,'x')"
    for target in (("live", "mine"), (book, "list")):                 # another portfolio's or a watchlist's batch
        with pytest.raises(sqlite3.IntegrityError), paper.transaction(temp_db) as c:
            c.execute(row, target)
    with paper.transaction(temp_db) as c:
        c.execute(row, (book, "mine"))


def test_nothing_to_change_cannot_be_applied(http, temp_db):
    book = make_book(temp_db)
    shown = preview(http, book, "update", "AAPL,10,100,900\n").json()
    assert not shown["can_apply"] and apply(http, book, shown["preview_id"]).status_code == 409


def test_deleting_an_imported_portfolio_removes_its_import_records(http, temp_db):
    book = make_book(temp_db)
    run_import(http, book, "append", "NVDA,3,50,120\n")
    workspace.delete_portfolio(temp_db, PROFILE, book)
    assert not table(temp_db, "import_batches") and not table(temp_db, "portfolio_adjustments")


# ---------------------------------------------------------------------------- authorization

def test_only_the_owner_can_preview_or_apply(http, temp_db):
    def sign_up(login):
        body = {"display_name": login, "login": login, "password": "Rudder!Lake7"}
        return http.post("/api/auth/sign-up", json=body).json()["account"]["id"]

    owner = sign_up("owner-user")
    with closing(sqlite3.connect(temp_db)) as c:
        book = c.execute("SELECT id FROM paper_portfolios WHERE profile_id=?", (owner,)).fetchone()[0]
    listed = http.post(f"/api/profiles/{owner}/watchlists", json={"name": "Mine", "symbols": ["SPY"]}).json()["id"]
    shown = {kind: preview(http, target, "append", "NVDA,3,50,120\n", kind).json()["preview_id"]
             for kind, target in (("portfolios", book), ("watchlists", listed))}
    http.post("/api/auth/sign-out")
    for status in (401, 403):
        for kind, target in (("portfolios", book), ("watchlists", listed)):
            assert preview(http, target, "append", "NVDA,3,50,120\n", kind).status_code == status
            assert apply(http, target, shown[kind], kind=kind).status_code == status
        if status == 401:
            sign_up("other-user")
    assert not table(temp_db, "import_batches")


def test_unknown_targets_are_404(http, temp_db):
    for kind in ("portfolios", "watchlists"):
        assert preview(http, uuid4(), "append", "NVDA,3,50,120\n", kind).status_code == 404
        assert apply(http, uuid4(), "x" * 20, kind=kind).status_code == 404


def test_imports_are_paper_only(http, temp_db):
    """A live account id cannot parse on the routes, and neither table can store one."""
    live = "lv_0123456789abcdef"
    for kind in ("portfolios", "watchlists"):
        assert preview(http, live, "append", "NVDA,3,50,120\n", kind).status_code == 422
        assert apply(http, live, "x" * 20, kind=kind).status_code == 422
    row = ("append", "0" * 64, 0, 0, 0, 0, 0, "2026-12-22T16:00:00+00:00", PROFILE)
    key = make_list(http, "SPY")
    for targets in ((live, None), (None, live), (None, None), ("live", key)):
        with pytest.raises(sqlite3.IntegrityError), paper.transaction(temp_db) as c:
            c.execute("INSERT INTO import_batches VALUES ('b',?,?,?,?,?,?,?,?,?,?,?)", (*targets, *row))
    with pytest.raises(sqlite3.IntegrityError), paper.transaction(temp_db) as c:
        c.execute("INSERT INTO import_batches VALUES ('b','live',NULL,?,?,?,?,?,?,?,?,?)", row)
        c.execute("""INSERT INTO portfolio_adjustments
                     (book,batch,symbol,quantity,price,value,basis,source,equity_value,last_order,applied_at)
                     VALUES (?,'b','SPY',1,'1','1','1','mark','1',0,'x')""", (live,))


# ---------------------------------------------------------------------------- watchlists

def make_list(http, *names, data=""):
    return http.post(f"/api/profiles/{PROFILE}/watchlists",
                     json={"name": "Core", "symbols": list(names), "data": data}).json()["id"]


def items(http, key):
    return {row["symbol"]: row for row in next(
        r for r in http.get(f"/api/profiles/{PROFILE}/watchlists").json() if r["id"] == key)["rows"]}


def test_watchlist_modes(http, temp_db):
    key = make_list(http, "SPY", data=HEAD + "AAPL,10,100,900\n")
    listed = {"kind": "watchlists"}
    shown, _ = run_import(http, key, "append", "AAPL,99,1,1\nNVDA,3,50,120\n", **listed)
    assert symbols(shown, "rejected") == ["AAPL"] and symbols(shown, "added") == ["NVDA"]
    assert items(http, key)["AAPL"]["shares"] == "10"
    shown, _ = run_import(http, key, "update", "SPY,,,\nAAPL,12,100,1000\nTSLA,,,\n", **listed)
    assert (symbols(shown, "unchanged"), symbols(shown, "modified"), symbols(shown, "added")) == (
        ["SPY"], ["AAPL"], ["TSLA"])
    assert items(http, key)["AAPL"]["shares"] == "12" and list(items(http, key)) == ["SPY", "AAPL", "NVDA", "TSLA"]
    # A symbols-only file never erases saved quantities in update mode.
    assert not preview(http, key, "update", "AAPL\n", "watchlists", "Symbol\n").json()["can_apply"]
    replace = preview(http, key, "replace", "QQQ\nSPY\n", "watchlists", "Symbol\n").json()
    assert symbols(replace, "removed") == ["AAPL", "NVDA", "TSLA"]
    assert apply(http, key, replace["preview_id"], kind="watchlists").status_code == 422
    assert apply(http, key, replace["preview_id"], "Core", kind="watchlists").status_code == 200
    assert list(items(http, key)) == ["QQQ", "SPY"]
    assert not table(temp_db, "portfolio_adjustments") and len(table(temp_db, "import_batches")) == 3
    assert http.delete(f"/api/profiles/{PROFILE}/watchlists/{key}").status_code == 204
    assert not table(temp_db, "import_batches")


def test_watchlist_edited_after_the_preview_is_stale(http, temp_db):
    key = make_list(http, "SPY")
    shown = preview(http, key, "append", "NVDA\n", "watchlists", "Symbol\n").json()["preview_id"]
    http.post(f"/api/profiles/{PROFILE}/watchlists", json={"id": key, "name": "Core", "symbols": ["SPY", "QQQ"]})
    assert apply(http, key, shown, kind="watchlists").status_code == 409
    assert list(items(http, key)) == ["SPY", "QQQ"]


def test_watchlist_import_leaves_active_run_symbols_alone(http, temp_db):
    key = make_list(http, "SPY", "AAPL")
    pa.start_automation(temp_db, pa.AutomationStart(legacy_mode=True, symbol="SPY", symbols=["SPY", "AAPL"], book="live", mode="sma"))
    before = table(temp_db, "run_symbols")
    run_import(http, key, "replace", "NVDA\n", "Core", "watchlists", "Symbol\n")
    assert before and table(temp_db, "run_symbols") == before


def test_watchlist_keeps_the_500_symbol_limit(http, temp_db):
    key = make_list(http, *(f"A{n}" for n in range(500)))
    shown = preview(http, key, "append", "NVDA\n", "watchlists", "Symbol\n").json()
    assert not shown["can_apply"] and "500" in shown["blockers"][0]


# ---------------------------------------------------------------------------- lookups under the write lock

def test_guard_lookups_use_indexes(temp_db):
    # Two indexes start with the same columns over the same rows, and which one is taken depends on the SQLite version.
    managed = ("automation_positions_book_symbol_active", "scanner_active_positions")
    with closing(sqlite3.connect(temp_db)) as c:
        for sql, index in ((imports.ORDERS, "scanner_pending_orders"), (imports.TICKETS, "tickets_working"),
                           (imports.MANAGED, managed),
                           (imports.LAST_BATCH["portfolio"], "import_batches_book"),
                           (imports.LAST_BATCH["watchlist"], "import_batches_watchlist"),
                           (imports.LAST_FILLS, "scanner_last_fill"),
                           (imports.LATEST_EVENTS[0], "scanner_last_fill"),
                           (imports.LATEST_EVENTS[1], "portfolio_adjustments_time"),
                           (imports.LATEST_EVENTS[2], "standing_portfolio_days")):
            plan = " ".join(row[-1] for row in c.execute("EXPLAIN QUERY PLAN " + sql, ("a",) * sql.count("?")))
            names = (index,) if isinstance(index, str) else index
            assert any(name in plan for name in names) and "SCAN" not in plan and "TEMP B-TREE" not in plan, plan
