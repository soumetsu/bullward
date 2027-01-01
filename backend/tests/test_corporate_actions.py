"""Corporate actions (Prompt 101): source readers, store, load_actions and the CSV import. Synthetic files only."""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
import sqlite3
from xml.sax.saxutils import escape
import zipfile

import pytest

from backend import corporate_action_sources as sources, corporate_actions as actions, database
from backend.corporate_action_sources import DISTRIBUTION, SPLIT, Event, SourceError

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
THROUGH = "2026-12-29"
MODIFIED = datetime(2026, 12, 30, 5, 18, tzinfo=UTC)     # 00:18 in New York, as the real file
PROFILE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
HEADER = ["FUND NAME", "TICKER", "CUSIP", "EX-DATE", "RECORD DATE", "PAYABLE DATE", "DIVIDEND ($)",
          "SHORT TERM CAPITAL GAIN ($)", "LONG TERM CAPITAL GAIN ($)", "FREQUENCY"]


def xlsx(rows, prefix=""):
    """A small workbook with shared strings, as State Street writes it. None leaves the cell out."""
    strings, body = [], []
    for number, row in enumerate(rows, 1):
        cells = []
        for column, value in enumerate(row):
            if value is not None:
                strings.append(str(value))
                cells.append(f'<c r="{chr(65 + column)}{number}" t="s"><v>{len(strings) - 1}</v></c>')
        body.append(f'<row r="{number}">{"".join(cells)}</row>')
    space = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as book:
        book.writestr("xl/sharedStrings.xml", f'<?xml version="1.0"?>{prefix}<sst {space}>' + "".join(
            f"<si><t>{escape(text)}</t></si>" for text in strings) + "</sst>")
        book.writestr("xl/worksheets/sheet1.xml",
                      f'<?xml version="1.0"?><worksheet {space}><sheetData>{"".join(body)}</sheetData></worksheet>')
    return out.getvalue()


def us(day):
    return date.fromisoformat(day).strftime("%m/%d/%Y")


def quarters(first="1993-03-19", last="2026-12-16", step=91):
    day, days = date.fromisoformat(last), []
    while day >= date.fromisoformat(first):
        days.append(day.isoformat())
        day -= timedelta(days=step)
    return days


def fund(symbol, days, cash="0.5", *, gains=(None, None), pay=None, frequency="Quarterly"):
    return [["Fund", symbol, "X", us(day), us(day), pay or us(sources.shift(day, 30)), cash, *gains, frequency] for day in days]


def workbook(*extra, spy=None):
    rows = [HEADER, *fund("SPY", quarters() if spy is None else spy)]
    for index in range(20):
        rows += fund("Z" + chr(65 + index), quarters("2026-01-01"))
    for more in extra:
        rows += more
    return xlsx([*rows, [], ["Disclosure: not investment advice."]])


def nav(symbol, series):
    return xlsx([["Fund Name:", "Fund"], ["Ticker Symbol:", symbol], [], ["Date", "NAV", "Shares Outstanding", "Total Net Assets"],
                 *[[date.fromisoformat(day).strftime("%d-%b-%Y"), value, shares, "1"] for day, value, shares in reversed(series)],
                 ["Past performance is not a reliable indicator."]])


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "actions.sqlite3"
    database.migrate_database(path)
    return path


def answer(db, source, symbol, kind, events, start="2017-01-01", end=THROUGH, now=NOW, **extra):
    return actions._save(db, source, f"{kind}:{symbol}", "test", now, [(symbol, kind, events, [(start, end)])],
                         entitlement="test", **extra)


def paid(symbol, day, cash, **extra):
    return Event(symbol, DISTRIBUTION, day, cash=cash, currency="USD", **extra)


def split(symbol, day, old=1., new=2.):
    return Event(symbol, SPLIT, day, split_from=old, split_to=new)


def load(db, symbol="ABC", start="2025-01-02", end="2026-12-29", **extra):
    return actions.load_actions(db, [symbol], start, end, now=NOW, **extra)


# --------------------------------------------------------------------------- readers

def test_issuer_workbook_adds_gains_and_keeps_unknown_dates_unknown():
    funds, _, _ = sources.issuer_distributions(workbook(
        fund("XLX", ["2026-12-18"], " 0.250000 ", gains=("0.10", "0.05"), pay="03/30/3026"),
        fund("BIL", ["2026-12-18", "2026-12-01"], "0.000000", frequency="Monthly")), THROUGH, MODIFIED)
    events, ranges = funds["XLX"]
    assert [(e.ex_date, e.cash, e.pay_date, e.currency, e.declared_at) for e in events] == [("2026-12-18", .4, None, "USD", None)]
    assert ranges == [("2026-12-18", THROUGH)]
    assert funds["BIL"] == ([], [("2026-12-01", THROUGH)])      # zero answers for its dates without being a distribution
    assert funds["SPY"][1] == [(min(quarters()), THROUGH)]


def test_issuer_pauses_longer_than_the_rhythm_are_holes():
    days = quarters("2024-01-01")
    missing = [day for day in days if not "2025-03-01" < day < "2025-10-01"]
    before, after = max(day for day in missing if day < "2025-03-01"), min(day for day in missing if day > "2025-10-01")
    funds, _, _ = sources.issuer_distributions(
        workbook(fund("XLX", missing), fund("OLD", quarters("2025-01-01", "2026-06-19"))), THROUGH, MODIFIED)
    assert funds["XLX"][1] == [(min(days), before), (after, THROUGH)]
    assert funds["OLD"][1][-1][1] == "2026-06-19"               # overdue: nothing is claimed after the last listed date


@pytest.mark.parametrize("published,newest,answered", [
    (datetime(2026, 12, 24, 5, 18, tzinfo=UTC), "2026-12-16", "2026-12-23"),       # nothing shows that the 24th is in it
    (datetime(2026, 12, 24, 5, 18, tzinfo=UTC), "2026-12-24", "2026-12-24"),
    (datetime(2026, 12, 24, 4, 18, tzinfo=UTC), "2026-12-29", "2026-12-23"),       # still the 23rd in New York
    (MODIFIED, "2026-12-16", THROUGH), (None, "2026-12-16", "2026-12-16")])
def test_a_file_answers_only_up_to_its_own_publication(published, newest, answered):
    funds, through, broken = sources.issuer_distributions(workbook(fund("NEW", [newest])), THROUGH, published)
    assert (through, broken) == (answered, set()) and funds["SPY"][1][-1][1] == answered


@pytest.mark.parametrize("column,value", [(6, "n/a"), (6, None), (6, ""), (3, "soon"), (7, "?")])
def test_a_fund_with_an_unreadable_cell_is_left_out_and_named(column, value):
    broken = fund("XLX", ["2026-12-18", "2026-09-18"])
    broken[1][column] = value
    funds, _, left_out = sources.issuer_distributions(workbook(broken), THROUGH, MODIFIED)
    assert "XLX" not in funds and left_out == {"XLX"}


async def test_a_blank_dividend_removes_nothing_that_is_stored(db):
    rows = fund("XLX", ["2026-12-18", "2026-09-18"])
    book, now = [workbook(rows)], NOW

    async def download(path):
        if "navhist" in path:
            raise SourceError("http_404")
        return book[0], MODIFIED
    assert (await actions.sync_issuer(db, now=now, download=download, pause=0))["distributions"] == "ok"
    stored = actions.list_events(db, "XLX")
    rows[0][6] = None
    book[0] = workbook(rows)
    result = await actions.sync_issuer(db, now=now + timedelta(days=1), download=download, pause=0)
    assert result["distributions"] == "partial" and len(stored) == 2 and actions.list_events(db, "XLX") == stored
    latest = actions.coverage_report(db, PROFILE, ["XLX"], "2026-09-18", THROUGH, now=now)["latest"]
    assert "unreadable_rows: XLX" in [row["detail"] for row in latest]


async def test_a_lagging_workbook_is_asked_again_the_same_day(db):
    async def download(path):
        if "navhist" in path:
            raise SourceError("http_404")
        return workbook(), datetime(2026, 12, 28, 6, tzinfo=UTC)
    sync = lambda now: actions.sync_issuer(db, now=now, download=download, pause=0)     # noqa: E731
    assert (await sync(NOW))["distributions"] == "partial"
    assert "distributions" in await sync(NOW + timedelta(minutes=61))
    assert any(text.startswith("SPY: no verified distribution record for 2026-12-28") for text in load(db, "SPY")["errors"])


def test_rows_that_a_source_no_longer_lists_are_mentioned(db):
    answer(db, "issuer", "ABC", DISTRIBUTION, [paid("ABC", "2026-03-06", .1), paid("ABC", "2026-06-05", .2)])
    answer(db, "issuer", "ABC", DISTRIBUTION, [paid("ABC", "2026-06-05", .2)], now=NOW + timedelta(hours=1))
    assert actions.coverage_report(db, PROFILE, ["ABC"], "2026-01-02", THROUGH, now=NOW)["latest"][0]["detail"] == "rows_no_longer_listed: 1"


@pytest.mark.parametrize("content,code", [
    (b"<html>maintenance</html>", "bad_workbook"),
    (xlsx([["TICKER", "AMOUNT"], ["SPY", "1"]]), "format_changed"),
    (xlsx([HEADER, *fund("SPY", quarters())]), "incomplete_file"),
    (workbook(spy=quarters("2020-01-01")), "incomplete_file"),
    (xlsx([HEADER], prefix='<!DOCTYPE a [<!ENTITY b "c">]>'), "bad_workbook"),
])
def test_damaged_or_hostile_workbooks_are_refused(content, code):
    with pytest.raises(SourceError, match=code):
        sources.issuer_distributions(content, THROUGH, MODIFIED)


def test_a_workbook_that_unpacks_too_large_is_refused(monkeypatch):
    monkeypatch.setattr(sources, "MAX_MEMBER", 10_000)
    with pytest.raises(SourceError, match="too_large"):
        sources.issuer_distributions(workbook(), THROUGH, MODIFIED)


def test_nav_history_shows_splits_but_not_crashes():
    series = [("2025-12-02", "290.0", "1000"), ("2025-12-03", "292.0", "1000"), ("2025-12-04", "291.0", "1010"),
              ("2025-12-05", "146.6", "2017"), ("2025-12-08", "110.0", "2050"), ("2025-12-09", "1101.0", "204")]
    events, ranges = sources.issuer_splits(nav("XLK", series), "XLK", THROUGH)
    assert [(e.ex_date, e.split_from, e.split_to) for e in events] == [("2025-12-05", 1, 2), ("2025-12-09", 10, 1)]
    assert ranges == [("2025-12-02", "2025-12-09")]


@pytest.mark.parametrize("nav_after,shares_after", [("57.0", "1754"), ("40.0", "1000"), ("66.0", "-")])
def test_an_unexplained_nav_jump_leaves_a_hole_instead_of_a_split(nav_after, shares_after):
    series = [("2025-12-03", "100", "1000"), ("2025-12-04", "100", "1000"), ("2025-12-05", nav_after, shares_after),
              ("2025-12-08", nav_after, shares_after)]
    events, ranges = sources.issuer_splits(nav("XLK", series), "XLK", THROUGH)
    assert events == [] and ranges == [("2025-12-03", "2025-12-04"), ("2025-12-06", "2025-12-08")]


def test_a_split_beside_a_missing_day_is_a_hole():
    series = [("2025-12-03", "292.0", "1000"), ("2025-12-05", "146.6", "2017"), ("2025-12-08", "147.0", "2017")]
    assert sources.issuer_splits(nav("XLK", series), "XLK", THROUGH) == ([], [("2025-12-03", "2025-12-03"), ("2025-12-06", "2025-12-08")])
    weekend = [("2025-12-05", "292.0", "1000"), ("2025-12-06", "146.6", "2017"), ("2025-12-08", "147.0", "2017")]
    assert sources.issuer_splits(nav("XLK", weekend), "XLK", THROUGH)[0] == []


def test_nav_history_of_another_fund_is_refused():
    with pytest.raises(SourceError, match="wrong_fund"):
        sources.issuer_splits(nav("XLE", [("2025-12-04", "1", "1"), ("2025-12-05", "1", "1")]), "XLK", THROUGH)


def massive_row(**extra):
    return {"id": "a", "ticker": "ABC", "cash_amount": .26, "currency": "USD", "ex_dividend_date": "2026-05-08",
            "pay_date": "2026-05-14", "record_date": "2026-05-08", "declaration_date": "2026-04-30"} | extra


def test_massive_rows_combine_specials_and_ignore_repeats():
    body = {"status": "OK", "results": [massive_row(), massive_row(), massive_row(id="b"),
                                        massive_row(id="c", cash_amount=1., pay_date="2026-06-01")]}
    (event,), end, broken = sources.massive_events(DISTRIBUTION, body, {"ABC": "ABC"}, "2025-01-01", THROUGH)
    assert (event.cash, event.pay_date, event.declared_at, end, broken) == (1.26, None, "2026-04-30", THROUGH, set())
    assert "payment dates" in event.note


def test_massive_cut_off_page_and_bad_rows_shorten_what_is_covered():
    rows = [massive_row(), massive_row(id="b", ticker="BRK.B", cash_amount=-1), massive_row(id="c", ex_dividend_date="2026-08-07")]
    events, end, broken = sources.massive_events(DISTRIBUTION, {"status": "OK", "results": rows, "next_url": "https://x.test"},
                                                 {"ABC": "ABC", "BRK.B": "BRK/B"}, "2025-01-01", THROUGH)
    assert ([e.ex_date for e in events], end, broken) == (["2026-05-08"], "2026-08-06", {"BRK/B"})
    for body in ({}, {"status": "ERROR", "results": []}, {"status": "OK", "results": [massive_row(ticker="EVIL")]}):
        with pytest.raises(SourceError, match="malformed"):
            sources.massive_events(DISTRIBUTION, body, {"ABC": "ABC"}, "2025-01-01", THROUGH)
    assert [sources.massive_symbol(s) for s in ("BRK/B", "BRK-B", "SPY", "BAC/PRB", "$SPX")] == ["BRK.B", "BRK.B", "SPY", None, None]


def test_webull_readers():
    row = {"share_date": "2026-03-15T00:00:00.000+0000", "pay_date": "2026-03-20T00:00:00.000+0000", "dps": "0.071616"}
    (event,) = sources.webull_fund_dividends([row], "QQQ")
    assert (event.ex_date, event.pay_date, event.cash, event.basis) == ("2026-03-15", "2026-03-20", .071616, "unverified")
    merge, forward = ({"split_date": "2026-01-15T00:00:00.000+0000", "split_type": kind, "from": 1, "to": 2} for kind in ("MERGE", "SPLIT"))
    assert [(e.split_from, e.split_to) for e in sources.webull_fund_splits([merge], "QQQ")] == [(2, 1)]
    assert [(e.split_from, e.split_to) for e in sources.webull_fund_splits([forward], "QQQ")] == [(1, 2)]
    stock = {"symbol": "ABC", "currency": "USD", "amount": "0.25", "ex_div_date": "2026-05-08", "div_type": "SCRIP_DIVIDEND"}
    assert "cash distribution" in sources.webull_calendar([stock], "ABC")[0].note
    with pytest.raises(SourceError):
        sources.webull_fund_dividends([row | {"share_date": "15/03/2026"}], "QQQ")
    # An unknown announcement is written as 1900. It must not discard the fund's whole history, unlike a wrong ex-date.
    unknown = "1900-01-01T12:00:00.000+0000"
    (event,) = sources.webull_fund_dividends([row | {"publish_date": unknown}], "TLT")
    assert (event.ex_date, event.cash, event.declared_at) == ("2026-03-15", .071616, None)
    for wrong in ({"share_date": unknown}, {"pay_date": unknown}, {"record_date": unknown},
                  {"publish_date": "1901-01-01"}, {"publish_date": "1900-01-01garbage"}):
        with pytest.raises(SourceError, match="bad_date"):
            sources.webull_fund_dividends([row | wrong], "TLT")


# --------------------------------------------------------------------------- store and load_actions

def test_migration_from_22_keeps_data_and_is_repeatable(tmp_path):
    path = tmp_path / "old.sqlite3"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database, "SCHEMA_VERSION", 22)
        database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("INSERT INTO workstation_profiles VALUES ('p', 'Kept', '', '')")
        connection.commit()
    database.migrate_database(path)
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT name FROM workstation_profiles WHERE id='p'").fetchone() == ("Kept",)
        assert connection.execute("SELECT count(*) FROM corp_action_events").fetchone() == (0,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unknown_is_an_error_and_an_unmigrated_database_says_so(db, tmp_path):
    result = load(db)
    assert result["events"] == {} and len(result["errors"]) == 2 and "no verified distribution" in result["errors"][0]
    assert "not a US stock" in actions.load_actions(db, ["SPY; DROP"], "2025-01-02", "2025-01-03", now=NOW)["errors"][0]
    with closing(sqlite3.connect(tmp_path / "empty.sqlite3")) as connection:
        connection.execute("CREATE TABLE t (x)")
    assert "not set up" in load(tmp_path / "empty.sqlite3")["errors"][0]
    for start, end in (("2025-01-03", "2025-01-02"), ("yesterday", "2025-01-02")):
        with pytest.raises(ValueError):
            load(db, start=start, end=end)


def test_answered_dates_without_distributions_are_fine_but_today_is_not(db):
    for kind in (DISTRIBUTION, SPLIT):
        answer(db, "issuer", "ABC", kind, [])
    assert load(db) == {"events": {}, "errors": [], "warnings": []}
    assert load(db, start="2016-12-31")["errors"] == []         # a weekend before the first answered day
    assert [text.split("for ")[1] for text in load(db, end="2026-12-30")["errors"]] == ["2026-12-30 to 2026-12-30."] * 2


def test_forward_split_scope_includes_symbols_without_dividends(db):
    answer(db, "issuer", "ABC", SPLIT, [split("ABC", "2025-12-05")])
    scope = dict(price_basis="as_traded", dividend_symbols={"SPY"})
    result = load(db, **scope)
    assert not result["errors"] and result["events"]["2025-12-05"]["ABC"]["split"] == 2.
    assert "no verified split" in load(db, "XYZ", **scope)["errors"][0]
    assert "no verified distribution" in load(db, price_basis="as_traded", dividend_symbols={"ABC"})["errors"][0]
    result = actions.load_actions(db, ["XYZ", "ABC"], "2026-12-01", THROUGH, now=NOW,
                                  price_basis="as_traded", dividend_symbols=iter([" abc "]))
    assert any(e.startswith("ABC: no verified distribution") for e in result["errors"])
    with pytest.raises(ValueError):
        load(db, dividend_symbols=set())


def test_amounts_move_to_schwabs_split_adjusted_basis(db):
    answer(db, "issuer", "ABC", DISTRIBUTION, [paid("ABC", "2025-09-22", .36, pay_date="2025-09-24"), paid("ABC", "2025-12-22", .22),
                                               paid("ABC", "2026-12-21", .25)])
    answer(db, "issuer", "ABC", SPLIT, [split("ABC", "2025-12-05"), split("ABC", "2026-06-05", 10, 1)])
    result = load(db)
    assert result["errors"] == []
    assert {day: entry["ABC"]["cash"] for day, entry in result["events"].items()} == {
        "2025-09-22": 1.8, "2025-12-22": 2.2, "2026-12-21": .25}
    assert result["events"]["2025-09-22"]["ABC"] == {"cash": 1.8, "pay_date": "2025-09-24", "split": 1.0}
    # The later split still counts when only the time before it is asked for.
    assert load(db, end="2025-10-01")["events"]["2025-09-22"]["ABC"]["cash"] == 1.8
    raw = load(db, price_basis="as_traded")["events"]
    assert raw["2025-09-22"]["ABC"]["cash"] == .36
    assert raw["2025-12-05"]["ABC"] == {"cash": 0., "pay_date": None, "split": 2.} and raw["2026-06-05"]["ABC"]["split"] == .1


def test_split_history_must_reach_the_present_for_an_old_window(db):
    answer(db, "issuer", "ABC", DISTRIBUTION, [])
    answer(db, "issuer", "ABC", SPLIT, [], end="2025-06-30")
    assert load(db, end="2025-03-31")["errors"] == ["ABC: no verified split record for 2025-07-01 to 2026-12-29."]
    answer(db, "issuer", "ABC", SPLIT, [], end="2026-12-23")       # the last days count too: Dec 24, 28 and 29
    assert load(db, end="2025-03-31")["errors"] == ["ABC: no verified split record for 2026-12-24 to 2026-12-29."]
    assert load(db, end="2025-03-31", price_basis="as_traded")["errors"] == []


@pytest.mark.parametrize("interval,stored", [("1d", "1d"), ("5m", "5m"), ("15m", "15m"), ("30m", "30m"), ("1h", "30m"), ("1h", "15m")])
def test_bars_saved_before_a_split_are_reported_for_their_interval(db, interval, stored):
    answer(db, "issuer", "ABC", DISTRIBUTION, [])
    answer(db, "issuer", "ABC", SPLIT, [split("ABC", "2025-12-05")])
    ms = lambda text: int(datetime.fromisoformat(text).timestamp() * 1000)      # noqa: E731

    def bar(fetched, at="2025-11-03T15:00+00:00"):
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("INSERT OR REPLACE INTO history_bars VALUES ('ABC',?,?,'schwab',1,1,1,1,0,NULL,NULL,'regular',1,?)",
                               (stored, ms(at), ms(fetched)))
            connection.commit()
    bar("2025-11-04T05:00+00:00")
    error, = load(db, interval=interval)["errors"]
    assert f"{stored} bars" in error and "old share basis" in error
    other = "1m" if interval != "1m" else "1d"
    assert load(db, interval=other)["errors"] == []             # another interval has its own bars
    assert load(db, interval=interval, price_basis="as_traded")["errors"] == []
    assert len(load(db, interval=interval, end="2025-11-28")["errors"]) == 1      # the split comes after the window
    assert load(db, interval=interval, start="2025-10-01", end="2025-10-31")["errors"] == []      # that bar is not in it
    bar("2025-12-05T13:00+00:00")       # the morning of the split, before the open
    assert len(load(db, interval=interval)["errors"]) == 1
    bar("2025-12-05T15:00+00:00")
    assert load(db, interval=interval)["errors"] == []


def test_an_unknown_interval_is_refused(db):
    with pytest.raises(ValueError, match="interval"):
        load(db, interval="2h")


def test_a_split_on_a_closed_day_changes_nothing_and_is_an_error(db):
    answer(db, "massive", "ABC", DISTRIBUTION, [paid("ABC", "2025-09-22", .36)])
    answer(db, "massive", "ABC", SPLIT, [split("ABC", "2025-12-06")])       # a Saturday
    for basis in ("split_adjusted", "as_traded"):
        result = load(db, price_basis=basis)
        assert result["errors"] == ["ABC 2025-12-06: the listed split date is not a trading day."]
        assert result["events"] == {"2025-09-22": {"ABC": {"cash": .36, "pay_date": None, "split": 1.}}}


def test_the_issuer_decides_distributions_and_other_sources_must_agree(db):
    day = "2026-09-18"
    answer(db, "issuer", "SPY", DISTRIBUTION, [paid("SPY", day, 1.888834)])
    answer(db, "issuer", "SPY", SPLIT, [])
    answer(db, "massive", "SPY", DISTRIBUTION, [paid("SPY", day, 1.89), paid("SPY", "2026-10-01", 5.)])
    result = load(db, "SPY")
    assert result["errors"] == [] and list(result["events"]) == [day] and result["events"][day]["SPY"]["cash"] == 1.888834
    assert len(result["warnings"]) == 1 and "issuer does not" in result["warnings"][0]
    for source, cash in (("webull", .30), ("massive", .25)):
        answer(db, source, "ABC", DISTRIBUTION, [paid("ABC", day, cash)])
        answer(db, source, "ABC", SPLIT, [split("ABC", "2025-12-05")] if source == "massive" else [])
    errors = load(db)["errors"]
    assert any("different figures" in text for text in errors) and any("webull does not" in text for text in errors)


def test_doubtful_rows_are_errors(db):
    answer(db, "massive", "ABC", SPLIT, [split("ABC", "2026-06-05")])
    answer(db, "webull", "ABC", DISTRIBUTION, [
        paid("ABC", "2026-03-06", .1, basis="unverified"), paid("ABC", "2026-06-05", .1), paid("ABC", "2026-08-01", .1),
        paid("ABC", "2026-09-04", .1, note="Odd."), Event("ABC", DISTRIBUTION, "2026-10-02", cash=.1, currency="CAD")])
    result = load(db)
    for text in ("before the later split", "share this ex-date", "not a trading day", "Odd.", "not in US dollars"):
        assert any(text in error for error in result["errors"]), text
    assert not {"2026-08-01", "2026-10-02"} & set(result["events"])


def test_repeat_correction_and_withdrawal_keep_history(db):
    first = [paid("ABC", "2026-03-06", .1), paid("ABC", "2026-06-05", .2)]
    assert answer(db, "massive", "ABC", DISTRIBUTION, first) == answer(db, "massive", "ABC", DISTRIBUTION, first) == "ok"
    assert len(actions.list_events(db, "ABC", history=True)) == 2
    answer(db, "massive", "ABC", DISTRIBUTION, [paid("ABC", "2026-06-05", .25)])
    assert [(row["ex_date"], row["cash"]) for row in actions.list_events(db, "ABC")] == [("2026-06-05", .25)]
    old = [row for row in actions.list_events(db, "abc", history=True) if row["superseded_at"]]
    assert sorted(row["cash"] for row in old) == [.1, .2]


def test_a_file_that_loses_many_rows_changes_nothing_for_that_fund(db):
    days = quarters("2024-01-01")
    answer(db, "issuer", "ABC", DISTRIBUTION, [paid("ABC", day, .1) for day in days], replace=True, end="2026-12-01")
    assert answer(db, "issuer", "ABC", DISTRIBUTION, [paid("ABC", days[0], .1)], replace=True) == "partial"
    assert len(actions.list_events(db, "ABC")) == len(days)
    assert load(db, start="2026-12-02")["errors"][0].endswith("2026-12-02 to 2026-12-29.")


async def test_issuer_sync_fills_spy_once_a_day_and_retries_failures(db):
    asked, broken = [], True
    days = [date(2025, 1, 2) + timedelta(days=i) for i in range(727)]
    history = nav("SPY", [(day.isoformat(), "600", "1000") for day in days if day.weekday() < 5])

    async def download(path):
        asked.append(path)
        if "navhist" in path and broken:
            raise SourceError("http_503")
        return (history if "navhist" in path else workbook()), MODIFIED

    sync = lambda now: actions.sync_issuer(db, now=now, download=download, pause=0)     # noqa: E731
    assert await sync(NOW) == {"distributions": "ok", "nav:SPY": "http_503"}
    assert "split" in load(db, "SPY")["errors"][0]
    broken = False
    assert await sync(NOW + timedelta(minutes=30)) == {}
    assert await sync(NOW + timedelta(minutes=61)) == {"nav:SPY": "ok"}
    result = load(db, "SPY", start="2025-01-02")
    assert result["errors"] == [] and len(result["events"]) == len([day for day in quarters() if day >= "2025-01-02"])
    assert await sync(NOW + timedelta(hours=8)) == {}
    assert set(await sync(NOW + timedelta(days=1))) == {"distributions", "nav:SPY"}
    assert set(asked) == {sources.ISSUER_DISTRIBUTIONS, sources.ISSUER_NAV.format("spy")}


def test_benchmark_reinvests_what_load_actions_returns(db):
    benchmark = pytest.importorskip("backend.benchmark")
    answer(db, "issuer", "SPY", DISTRIBUTION, [paid("SPY", "2026-12-18", 2.)])
    answer(db, "issuer", "SPY", SPLIT, [])
    found, ledger = load(db, "SPY", start="2026-12-17", end="2026-12-18"), benchmark.SpyLedger(1000, 100)
    assert found["errors"] == []
    for day in ("2026-12-17", "2026-12-18"):
        entry = found["events"].get(day, {}).get("SPY", {"cash": 0., "split": 1.})
        total, price = ledger.mark(day, 100, dividend=entry["cash"], split=entry["split"])
    assert (round(total, 6), price) == (1020., 1000.)


# --------------------------------------------------------------------------- CSV

CSV = """symbol,kind,ex_date,pay_date,cash_amount,split_from,split_to
abc,distribution,2018-02-09,2018-02-15,0.63,,
ABC,split,2020-08-31,,,1,4
"""


def bring(db, text=CSV, profile=PROFILE, **extra):
    return actions.import_csv(db, profile, text, origin="Company investor relations page", now=NOW, **extra)


ALL = {"coverage_start": "2017-01-03", "coverage_end": THROUGH, "coverage_kinds": (DISTRIBUTION, SPLIT)}


def test_csv_import_is_repeatable_and_fills_older_history(db):
    dry = bring(db, dry_run=True, **ALL)
    assert (dry["added"], dry["batch_id"]) == (2, None) and actions.list_events(db, "ABC", profile_id=PROFILE) == []
    done = bring(db, "\ufeff" + CSV, coverage_symbols=["none"], **ALL)
    assert (done["added"], done["symbols"]) == (2, ["ABC", "NONE"])
    assert bring(db, **ALL)["unchanged"] == 2
    result = load(db, start="2017-01-03", profile_id=PROFILE)
    assert result["errors"] == [] and result["events"]["2018-02-09"]["ABC"]["cash"] == .1575
    assert load(db, "NONE", start="2017-01-03", profile_id=PROFILE) == {"events": {}, "errors": [], "warnings": []}
    assert bring(db, CSV.replace("0.63", "0.64"))["corrected"] == 1


def test_csv_without_a_claim_adds_no_coverage(db):
    bring(db)
    assert len(load(db, start="2017-01-03", profile_id=PROFILE)["errors"]) == 2


@pytest.mark.parametrize("old,new,problem", [
    ("2018-02-09", "2018-02-10", "not a US trading day"), ("2018-02-09", "09/02/2018", "YYYY-MM-DD"),
    ("0.63", "-1", "not a valid number"), ("0.63", "nan", "not a valid number"), ("0.63", "", "needs cash_amount"),
    ("1,4", "1,1", "not a valid number"), ("2018-02-15", "2010-02-15", "does not fit"), ("abc", "=cmd()", "symbol is not valid"),
    ("cash_amount", "price", "must name the columns"), (",0.63,,", ",0.63", "number of columns"),
    ("ABC,split,2020-08-31,,,1,4", "ABC,distribution,2018-02-09,,0.7,,", "two different"),
])
def test_csv_refuses_the_whole_file_for_one_bad_line(db, old, new, problem):
    with pytest.raises(actions.ImportProblem) as caught:
        bring(db, CSV.replace(old, new))
    assert any(problem in text for text in caught.value.problems), caught.value.problems
    assert actions.list_events(db, "ABC", profile_id=PROFILE) == []


@pytest.mark.parametrize("claim", [ALL | {"coverage_end": "2026-12-30"}, ALL | {"coverage_kinds": ()}, ALL | {"coverage_start": None}])
def test_csv_claims_need_a_kind_and_past_dates(db, claim):
    with pytest.raises(actions.ImportProblem):
        bring(db, **claim)


def test_csv_conflicts_with_a_shared_source(db):
    answer(db, "massive", "ABC", DISTRIBUTION, [paid("ABC", "2018-02-09", .99)])
    assert bring(db, **ALL)["conflicts"] == [{"symbol": "ABC", "ex_date": "2018-02-09", "source": "massive"}]


def report(db, profile):
    return actions.coverage_report(db, profile, ["ABC", "NONE"], "2017-01-03", THROUGH, now=NOW)


def test_imports_belong_to_their_profile(db):
    own = {"start": "2017-01-03", "profile_id": PROFILE}
    before = report(db, OTHER)
    done = bring(db, coverage_symbols=["none"], **ALL)
    # Neither rows, claims nor the origin reach anybody else, and nobody is the default.
    assert load(db, **own)["errors"] == [] and load(db, **own)["events"]["2018-02-09"]["ABC"]["cash"] == .1575
    for other in ({"start": "2017-01-03"}, own | {"profile_id": OTHER}):
        assert load(db, **other)["events"] == {} and len(load(db, **other)["errors"]) == 2
        assert len(load(db, "NONE", **other)["errors"]) == 2
    assert report(db, OTHER) == before and report(db, PROFILE)["ready"]
    for profile in (None, OTHER):
        assert actions.list_events(db, "ABC", profile_id=profile, history=True) == []
    # The other profile's own figures, corrections and withdrawal leave this one as it was.
    mine = (load(db, **own), report(db, PROFILE), actions.list_events(db, "ABC", profile_id=PROFILE, history=True))
    theirs = bring(db, CSV.replace("0.63", "0.5"), profile=OTHER, **ALL)
    assert (theirs["added"], theirs["corrected"], theirs["conflicts"]) == (2, 0, [])
    assert bring(db, CSV.replace("0.63", "0.4"), profile=OTHER)["corrected"] == 1
    assert load(db, **own | {"profile_id": OTHER})["events"]["2018-02-09"]["ABC"]["cash"] == .1
    header_only = bring(db, CSV.splitlines()[0], profile=OTHER, coverage_symbols=["ABC"], **ALL)
    assert actions.withdraw_import(db, OTHER, done["batch_id"], now=NOW) is None
    for batch in (theirs, header_only):
        assert actions.withdraw_import(db, OTHER, batch["batch_id"], now=NOW) is not None
    assert mine == (load(db, **own), report(db, PROFILE), actions.list_events(db, "ABC", profile_id=PROFILE, history=True))


def test_a_header_only_claim_covers_its_own_profile_only(db):
    bring(db, CSV.splitlines()[0], coverage_symbols=["ABC"], **ALL)
    assert load(db, start="2017-01-03", profile_id=PROFILE) == {"events": {}, "errors": [], "warnings": []}
    assert len(load(db, start="2017-01-03", profile_id=OTHER)["errors"]) == 2


def test_taking_back_an_import_reopens_the_profiles_own_gaps(db):
    first = bring(db, **ALL)
    assert bring(db, **ALL)["unchanged"] == 2       # a second claim that rests on the rows of the first
    assert actions.withdraw_import(db, PROFILE, first["batch_id"], now=NOW)["withdrawn"] == 2
    assert actions.withdraw_import(db, PROFILE, first["batch_id"], now=NOW) is None
    assert len(load(db, start="2017-01-03", profile_id=PROFILE)["errors"]) == 2


@pytest.mark.parametrize("statement", [
    "INSERT INTO corp_action_fetches (id, source, dataset, origin, started_at, status) VALUES ('x','csv','csv','o','t','ok')",
    "UPDATE corp_action_events SET profile_id=NULL WHERE source='csv'", "UPDATE corp_action_coverage SET profile_id=NULL",
    "UPDATE corp_action_events SET source='issuer'"])
def test_the_schema_keeps_an_owner_on_every_import(db, statement):
    bring(db, **ALL)
    with closing(sqlite3.connect(db)) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(statement)

