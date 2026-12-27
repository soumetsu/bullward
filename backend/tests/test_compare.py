"""Prompt 89: stocks and paper portfolios against the market indexes. Offline: bars come from a seeded temporary cache,
and the stand-in Schwab client counts every request it gets."""
import asyncio
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from backend import auth, compare, history, main, schwab
from backend.timeframes import EASTERN, session_bounds
from backend.workspace import DEFAULT_PROFILE_ID, PortfolioCreate, create_portfolio

NOW = int(datetime(2026, 12, 16, 20, tzinfo=EASTERN).timestamp() * 1000)        # Wednesday evening, daily bars are final
MINUTE = 60_000


class Schwab:
    """No price is ever fetched: the shared client answers that nobody signed in."""

    def __init__(self, remaining=120):
        self.limiter = SimpleNamespace(remaining=remaining, kept=0)
        self.asked = 0

    def state(self):
        self.asked += 1
        return "needs_login"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    client = Schwab()
    monkeypatch.setattr(compare, "_client", client)
    monkeypatch.setattr(compare, "_cache", {})
    return client


def sessions(first, last=date(2026, 12, 16)):
    return [day for offset in range((last - first).days + 1) if session_bounds(day := first + timedelta(days=offset))]


def close_of(day):
    return int(session_bounds(day)[1].timestamp() * 1000)


def bar(symbol, interval, ts, price):
    return dict(symbol=symbol, interval=interval, ts_ms=ts, open=price, high=price, low=price, close=price, volume=1000,
                session="regular", source="schwab", adjusted=True)


def daily(db, symbol, prices, *, complete=True):
    """Save {day: close}. Unless told otherwise, nothing is missing that Schwab would be asked for."""
    history.upsert_bars(db, [bar(symbol, "1d", compare._midnight(day), price) for day, price in prices.items()])
    if complete:
        with closing(sqlite3.connect(db)) as c, c:
            c.execute("INSERT OR REPLACE INTO history_coverage VALUES (?,?,?,?,?,?)",
                      (symbol, "1d", "schwab", compare._midnight(date(2025, 11, 1)), compare._midnight(date(2026, 12, 17)), 1))


def steps(first, *changes, last=date(2026, 12, 16)):
    """Closes for every session: each (day, price) holds until the next one."""
    out, price = {}, changes[0][1]
    for day in sessions(first, last):
        price = next((value for at, value in reversed(changes) if at <= day), price)
        out[day] = price
    return out


def make_book(db, cash="1000", csv="", name="Mine", profile=DEFAULT_PROFILE_ID):
    return create_portfolio(db, profile, PortfolioCreate(name=name, symbol="AAPL", holdings_csv=csv, starting_cash=cash),
                            starting_cash=Decimal(cash))["id"]


def at(day, hour=12, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=EASTERN).astimezone(UTC).isoformat()


def trade(db, book, when, symbol, quantity, price):
    """A filled order with the balances that the real fill leaves."""
    with closing(sqlite3.connect(db)) as c, c:
        order = c.execute("""INSERT INTO paper_orders (account_id,request_id,symbol,action,side,requested_quantity,quantity,
                             submitted_at,after_id,status) VALUES (?,?,?,?,?,?,?,?,0,'filled')""",
                          (book, f"{symbol}{when}{quantity}", symbol, "buy" if quantity > 0 else "sell",
                           "buy" if quantity > 0 else "sell", str(abs(quantity)), abs(quantity), when)).lastrowid
        c.execute("INSERT INTO paper_fills VALUES (?,1,?,?)", (order, str(price), when))
        settle(c, book, symbol, quantity, quantity * price)


def settle(c, book, symbol, quantity, cost):
    cash = Decimal(c.execute("SELECT cash FROM paper_accounts WHERE id=?", (book,)).fetchone()[0])
    c.execute("UPDATE paper_accounts SET cash=? WHERE id=?", (str(cash - Decimal(str(cost))), book))
    if c.execute("SELECT symbol FROM paper_accounts WHERE id=?", (book,)).fetchone()[0] == symbol:
        c.execute("UPDATE paper_accounts SET shares=shares+? WHERE id=?", (quantity, book))
    else:
        c.execute("INSERT OR IGNORE INTO paper_positions VALUES (?,?,0,'0')", (book, symbol))
        c.execute("UPDATE paper_positions SET shares=shares+? WHERE account_id=? AND symbol=?", (quantity, book, symbol))


def deposit(db, book, when, amount):
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("INSERT INTO portfolio_contributions VALUES (?,?,?,?)", (book, when, str(amount), when))
        settle(c, book, "AAPL", 0, -amount)


def imported(db, book, when):
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("UPDATE opening_positions SET imported=? WHERE book=?", (when, book))


def portfolio(db, book, key="1M", benchmarks=("SPY",), now=NOW, profile=DEFAULT_PROFILE_ID):
    return asyncio.run(compare.compare_portfolio(db, book, profile, key, benchmarks, now))


def stocks(db, symbols, key="1M", now=NOW):
    return asyncio.run(compare.compare_symbols(db, symbols, key, now))


def changes(line):
    return {compare._day(end - 1): change for end, change in line["points"]}


# ---------------------------------------------------------------------------- stocks

def test_lines_start_together_at_the_close_before_the_range(temp_db, offline):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 11, 20), 110), (date(2026, 12, 16), 121)))
    daily(temp_db, "AAPL", steps(date(2025, 12, 1), (date(2025, 12, 1), 50), (date(2026, 11, 13), 40), (date(2026, 12, 1), 50)))
    found = stocks(temp_db, ["AAPL", "SPY"])
    apple, spy = found["lines"]
    assert found["start"] == close_of(date(2026, 11, 13)), "Nov 16 is a Monday, so Friday's close is the start"
    assert apple["points"][0] == [found["start"], 0] and spy["points"][0] == [found["start"], 0]
    assert apple["change"] == 25 and spy["change"] == 21
    assert apple["versus"] == 4 and spy["versus"] is None
    assert apple["name"] is None and spy["name"] == "S&P 500"
    assert found["notes"] == ["Closing prices through Dec 16."]
    assert offline.asked == 0, "everything was already saved"


@pytest.mark.parametrize("key, first", [("3M", date(2026, 9, 15)), ("6M", date(2026, 6, 15)), ("YTD", date(2025, 12, 31)),
                                        ("1Y", date(2025, 12, 15))])
def test_daily_ranges_use_the_last_close_before_them(temp_db, key, first):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100)))
    assert stocks(temp_db, ["SPY"], key)["start"] == close_of(first)


def test_month_ends_are_clamped():
    march = int(datetime(2026, 3, 31, 12, tzinfo=EASTERN).timestamp() * 1000)
    assert compare._start("1M", march) == date(2026, 2, 28)
    assert compare._start("YTD", march) == date(2026, 1, 1)


def test_intraday_ranges_count_sessions(temp_db):
    days = sessions(date(2026, 12, 7))
    for symbol, last in (("SPY", 101.0), ("AAPL", 99.0)):
        for interval, size in (("5m", 5), ("15m", 15)):
            bars = []
            for day in days:
                opened = int(session_bounds(day)[0].timestamp() * 1000)
                bars += [bar(symbol, interval, opened + step * size * MINUTE, last if day == days[-1] else 100.0)
                         for step in range(390 // size)]
            history.store_fetch(temp_db, symbol, interval, "schwab", bars, (compare._midnight(date(2026, 12, 1)), NOW), 1)
    day, week = stocks(temp_db, ["AAPL", "SPY"], "1D"), stocks(temp_db, ["AAPL", "SPY"], "5D")
    assert day["interval"] == "5m" and day["start"] == close_of(days[-2]) and len(day["lines"][0]["points"]) == 79
    assert week["interval"] == "15m" and week["start"] == close_of(days[-6]) and len(week["lines"][0]["points"]) == 131
    assert [line["change"] for line in day["lines"]] == [-1, 1] and day["lines"][0]["versus"] == -2
    assert day["notes"] == [], "the chart shows today, so nothing has to be explained"


def test_a_new_stock_is_measured_over_its_own_days(temp_db):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 11, 20), 200), (date(2026, 12, 10), 220)))
    daily(temp_db, "NEWCO", steps(date(2026, 12, 1), (date(2026, 12, 1), 10), (date(2026, 12, 14), 12)))
    new, spy = stocks(temp_db, ["NEWCO", "SPY"])["lines"]
    assert spy["change"] == 120
    assert new["since"] == close_of(date(2026, 12, 1)) and new["change"] == 20
    assert new["versus"] == 10, "20 % against the 10 % of the same days, not against 120 %"


def test_an_old_cache_is_compared_over_the_days_it_has(temp_db):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 12, 16), 150)))
    daily(temp_db, "AAPL", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 12, 1), 110),
                                 last=date(2026, 12, 14)), complete=False)
    apple = stocks(temp_db, ["AAPL"])["lines"][0]
    assert apple["change"] == 10 and apple["versus"] == 10, "SPY's jump on Dec 16 has no counterpart"
    assert apple["through"] == close_of(date(2026, 12, 14))
    assert apple["message"].startswith("Schwab login required")


def test_missing_and_broken_prices(temp_db):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100)))
    daily(temp_db, "AAPL", {**steps(date(2025, 12, 1), (date(2025, 12, 1), 100)), date(2026, 12, 10): float("inf"),
                            date(2026, 12, 11): 0.0})
    apple, none = stocks(temp_db, ["AAPL", "NONE"])["lines"]
    json.dumps(apple, allow_nan=False)
    assert apple["change"] == 0 and date(2026, 12, 10) not in changes(apple)
    assert none["points"] == [] and none["change"] is None and none["versus"] is None and none["message"]


def test_without_index_prices_a_stock_still_shows(temp_db):
    daily(temp_db, "AAPL", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 12, 1), 110)))
    apple, spy = stocks(temp_db, ["AAPL", "SPY"])["lines"]
    assert apple["change"] == 10 and apple["versus"] is None and spy["points"] == []
    assert stocks(temp_db, ["NONE"])["lines"][0]["points"] == []


def test_the_trading_feed_keeps_its_requests(temp_db, offline):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100)), complete=False)
    offline.limiter.remaining = compare.BUDGET - 1
    found = stocks(temp_db, ["SPY"])
    assert offline.asked == 0 and found["lines"][0]["change"] == 0, "saved prices still show"
    assert "still loading" in found["notes"][-1]


def test_prices_are_remembered_and_requested_a_few_at_a_time(temp_db, monkeypatch):
    running, most, asked = 0, 0, []

    async def slow(symbol, *args, **kwargs):
        nonlocal running, most
        asked.append(symbol)
        running += 1
        most = max(most, running)
        await asyncio.sleep(.002)
        running -= 1
        return dict(bars=[], message="", status="ok")
    monkeypatch.setattr(history, "get_history", slow)
    many = [f"S{index}" for index in range(20)]
    asyncio.run(compare._load(temp_db, many, "1Y", NOW))
    asyncio.run(compare._load(temp_db, many, "1M", NOW))
    assert most == compare.PARALLEL and len(asked) == 20, "one request serves every daily range"


def test_a_price_error_is_not_a_server_error(temp_db, monkeypatch):
    async def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(history, "get_history", broken)
    line = stocks(temp_db, ["AAPL"])["lines"][0]
    assert line["message"] == "Prices could not be read (OperationalError)."


# ---------------------------------------------------------------------------- portfolios

@pytest.fixture
def market(temp_db):
    daily(temp_db, "SPY", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 12, 9), 105), (date(2026, 12, 15), 110)))
    daily(temp_db, "QQQ", steps(date(2025, 12, 1), (date(2025, 12, 1), 100), (date(2026, 12, 10), 90)))
    daily(temp_db, "AAPL", steps(date(2025, 12, 1), (date(2025, 12, 1), 10), (date(2026, 12, 9), 12), (date(2026, 12, 14), 9)))
    return temp_db


def test_the_first_day_counts_from_the_close_before_it(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    found = portfolio(market, book, benchmarks=("SPY", "QQQ"))
    mine, spy, qqq = found["lines"]
    assert found["start"] == close_of(date(2026, 12, 7)) and found["through"] == close_of(date(2026, 12, 16))
    assert changes(mine) == {date(2026, 12, 7): 0, date(2026, 12, 8): 0, date(2026, 12, 9): 10, date(2026, 12, 10): 10,
                             date(2026, 12, 11): 10, date(2026, 12, 14): -5, date(2026, 12, 15): -5, date(2026, 12, 16): -5}
    assert mine["drawdown"] == pytest.approx(-13.6364) and mine["change"] == -5
    assert spy["change"] == 10 and spy["versus"] == -15, "the index covers the same days"
    assert qqq["change"] == -10 and qqq["versus"] == 5
    assert spy["points"][0][0] == mine["points"][0][0]
    assert found["estimated"] == 0 and found["message"] == ""
    assert found["notes"] == ["Closing prices through Dec 16.", "Since Dec 7, the first close to compare from."]


def test_older_history_is_carried_into_the_range(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 3, 3)), "AAPL", 100, 8)       # 1000 -> 200 cash and 100 shares
    trade(market, book, at(date(2026, 4, 1)), "MSFT", 1, 100)
    trade(market, book, at(date(2026, 4, 2)), "MSFT", -1, 200)      # sold long before the range: needs no price
    found = portfolio(market, book)
    assert found["lines"][0]["change"] == round((300 + 900) / (300 + 1000) * 100 - 100, 4)
    assert not any("MSFT" in note or "Since" in note for note in found["notes"])


def test_a_day_trade_needs_no_closing_price(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8), 11), "QUICK", 10, 50)
    trade(market, book, at(date(2026, 12, 8), 12), "QUICK", -10, 60)
    found = portfolio(market, book)
    assert found["lines"][0]["change"] == 10 and found["estimated"] == 0
    assert not any("QUICK" in note for note in found["notes"])


def test_deposits_are_not_a_gain(market):
    """The old version divided a day's gain by the small value before a deposit, which gave -200 %."""
    book = make_book(market, "100")
    trade(market, book, at(date(2026, 12, 7)), "AAPL", 1, 10)
    deposit(market, book, at(date(2026, 12, 9), 10), 9900)
    trade(market, book, at(date(2026, 12, 9), 11), "AAPL", 800, 12.5)
    mine = changes(portfolio(market, book)["lines"][0])
    # Dec 9: the first share opens at 12 and is worth 12.1667 at 10 AM, on the way to the 12.5 paid at 11. So 100 became
    # 102.1667 before the deposit, which adds nothing. Then 800 shares bought at 12.5 close at 12, and at 9 on Dec 14.
    before, after = (90 + 12 + .5 / 3) / 100, 90 + 12 + .5 / 3 + 9900
    assert mine[date(2026, 12, 8)] == 0
    assert mine[date(2026, 12, 9)] == pytest.approx((before * (801 * 12 - 10) / after - 1) * 100, abs=1e-3)
    assert mine[date(2026, 12, 16)] == pytest.approx((before * (801 * 9 - 10) / after - 1) * 100, abs=1e-3)


DEC_1, DEC_2 = date(2026, 12, 1), date(2026, 12, 2)
HELD = ("book", "AAPL", 1)


def moment(day, hour, minute=0):
    return compare._ms(at(day, hour, minute))


def two_days(close, opened=None):
    """100 at the close of Dec 1, then the given open and close on Dec 2."""
    second = bar("X", "1d", compare._midnight(DEC_2), close)
    return compare.Closes([bar("X", "1d", compare._midnight(DEC_1), 100), {**second, "open": opened or close}])


def day_change(*flows, prices, held=HELD, cash=1000):
    """Percent change on Dec 2 of a book that holds ten shares bought at 100 on Dec 1, beside this much cash."""
    events = [(moment(DEC_1, 10), 0, "cash", None, 0, 1000 + cash), (moment(DEC_1, 10), 1, "trade", held, 10, 100), *flows]
    points, _ = compare.replay(sorted(events, key=lambda event: event[:2]), [close_of(DEC_1), close_of(DEC_2)], prices)
    return pytest.approx(compare._percent(points[-1][1]), abs=1e-3)


def test_a_gap_at_the_open_belongs_to_what_was_held_before_new_money(market):
    """Review of Prompt 89: these showed 91.67, 4.55 and 1 percent when holdings kept their last close until the evening."""
    arrives, msft = (moment(DEC_2, 11), 0, "import", HELD, 100, 180), ("book", "MSFT", 1)
    doubled = two_days(200)
    assert day_change(arrives, prices={"AAPL": doubled}) == 50
    assert day_change(arrives, prices={"AAPL": doubled, "MSFT": doubled}, held=msft) == 50
    assert day_change((moment(DEC_2, 11), 0, "cash", None, 0, 9000), prices={"AAPL": two_days(110)}, cash=0) == 10


def test_new_money_takes_part_only_in_the_rest_of_the_day():
    # 12:45 is halfway between the open at 100 and the close at 110: 1,000 grew by 5 %, then 10,050 by 50.
    cash = (moment(DEC_2, 12, 45), 0, "cash", None, 0, 9000)
    assert day_change(cash, prices={"AAPL": two_days(110, 100)}, cash=0) == (1.05 * 10_100 / 10_050 - 1) * 100
    # Before the open and after the close of the day before, nothing has moved yet.
    for early in (moment(DEC_2, 8), moment(DEC_1, 18)):
        assert day_change((early, 0, "cash", None, 0, 9000), prices={"AAPL": two_days(110)}, cash=0) == 1


def test_a_later_sale_shows_what_a_holding_was_worth_when_money_arrived():
    """The stock doubles after the sale, which is no gain of this book. At 11 it is worth 107.5, on the way to the sale at 110."""
    cash, sale = (moment(DEC_2, 11), 0, "cash", None, 0, 9000), (moment(DEC_2, 11, 30), 1, "trade", HELD, -10, 110)
    assert day_change(cash, sale, prices={"AAPL": two_days(200, 100)}, cash=0) == (1.075 * 10_100 / 10_075 - 1) * 100


def test_an_import_at_night_arrives_at_the_last_close():
    arrives = (moment(DEC_1, 20), 0, "import", ("book", "MSFT", 1), 10, 5)
    # 1,000 in cash and 1,000 in AAPL, then 1,000 in MSFT. Only MSFT moves on Dec 2, by 50 %.
    assert day_change(arrives, prices={"AAPL": two_days(100), "MSFT": two_days(150)}) == 500 / 3000 * 100


def test_a_holding_without_recorded_prices_keeps_its_last_fill():
    events = [(moment(DEC_1, 10), 0, "cash", None, 0, 2000), (moment(DEC_1, 10), 1, "trade", HELD, 10, 100),
              (moment(DEC_2, 11), 0, "cash", None, 0, 8000)]
    points, unpriced = compare.replay(events, [close_of(DEC_1), close_of(DEC_2)], {"AAPL": compare.Closes()})
    assert points == [(close_of(DEC_1), 1, True), (close_of(DEC_2), 1, True)] and unpriced == {"AAPL"}


@pytest.mark.parametrize("hour, price", [
    (11, 3), (15, 3), (15.5, 3.5), (17, 4), (8, 1)])
def test_an_option_has_no_opening_price(hour, price):
    """Its bid of the day before says little about the next session, so the first bid of that session counts until then."""
    bids, code = compare.Closes(), ("book", "AAPL270115C00010000", 100)
    bids.ends, bids.prices = [moment(DEC_1, 15), moment(DEC_2, 15), close_of(DEC_2)], [1, 3, 4]
    assert compare.Known([], {code[1]: bids}).at(code, moment(DEC_2, int(hour), int(hour % 1 * 60)))[1] == price


def test_a_value_that_rests_on_a_fill_stays_an_estimate_after_new_money():
    """AAPL has no bar on Dec 2, so its fill at 120 stands in, with and without a deposit after it."""
    prices = {"AAPL": compare.Closes([bar("AAPL", "1d", compare._midnight(DEC_1), 100)])}
    events = [(moment(DEC_1, 10), 0, "cash", None, 0, 2000), (moment(DEC_1, 10), 1, "trade", HELD, 10, 100),
              (moment(DEC_2, 10), 1, "trade", HELD, 1, 120)]
    for flows in ([], [(moment(DEC_2, 11), 0, "cash", None, 0, 500)]):
        points, unpriced = compare.replay(events + flows, [close_of(DEC_1), close_of(DEC_2)], prices)
        assert [estimated for *_, estimated in points] == [False, True] and unpriced == {"AAPL"}


def test_a_later_fill_says_nothing_about_a_holding_without_recorded_prices():
    tiny, dec_3 = ("book", "TINY", 1), date(2026, 12, 3)
    events = [(moment(DEC_1, 10), 0, "cash", None, 0, 1000), (moment(DEC_1, 10), 0, "import", tiny, 100, 5),
              (moment(DEC_2, 11), 0, "cash", None, 0, 500), (moment(dec_3, 12), 1, "trade", tiny, 1, 8)]
    points, _ = compare.replay(events, [close_of(day) for day in (DEC_1, DEC_2, dec_3)], {"TINY": compare.Closes()})
    assert [growth for _, growth, _ in points] == [1, 1, pytest.approx(2300 / 2000)]


def test_a_bid_of_the_next_day_is_not_mixed_into_this_one():
    bids, code = compare.Closes(), ("book", "AAPL270115C00010000", 100)
    bids.ends, bids.prices = [moment(date(2026, 12, 3), 15)], [9]
    known = compare.Known([(moment(DEC_2, 10), 1, "trade", code, 1, 2)], {code[1]: bids})
    assert known.at(code, moment(DEC_2, 11)) == (moment(DEC_2, 10), 2, False)
    assert known.at(code, moment(DEC_1, 11)) == (moment(DEC_1, 11), 2, False), "nothing earlier is known"


def test_a_gain_before_a_deposit_of_the_same_day_is_kept(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    trade(market, book, at(date(2026, 12, 9), 11), "AAPL", -10, 12)     # 1000 is 1100 now
    deposit(market, book, at(date(2026, 12, 9), 12), 5000)
    assert changes(portfolio(market, book)["lines"][0])[date(2026, 12, 9)] == 10


def test_a_deposit_before_the_first_trade_belongs_to_the_start(market):
    book = make_book(market, "0")
    deposit(market, book, at(date(2026, 11, 20)), 1000)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    found = portfolio(market, book)
    assert found["start"] == close_of(date(2026, 12, 7)) and found["lines"][0]["change"] == -5


IMPORT = "Symbol,Quantity,Value $,Cost Basis\nAAPL,10,50,40\n"


def test_an_imported_portfolio_counts_as_held_from_the_start_of_the_range(market):
    book = make_book(market, "0", IMPORT)
    imported(market, book, at(date(2026, 12, 9)))
    found = portfolio(market, book)
    mine, spy = found["lines"]
    assert found["start"] == close_of(date(2026, 11, 13)) == mine["points"][0][0]
    assert changes(mine)[date(2026, 12, 8)] == 0 and changes(mine)[date(2026, 12, 9)] == 20
    assert mine["change"] == -10 and spy["change"] == 10 and spy["versus"] == -20, "AAPL went from 10 to 9"
    assert found["assumed"] == moment(date(2026, 12, 9), 12) and found["estimated"] == 0
    assert found["notes"] == ["Closing prices through Dec 16.",
                              "Before Dec 9, imported shares count as if you had held them all along: the file has their "
                              "average prices, but not when they were bought."]


def test_the_average_prices_of_an_import_give_the_real_gain(market):
    book = make_book(market, "50", IMPORT + "NONE,5,60,100\n")
    imported(market, book, at(date(2026, 12, 9)))
    found = portfolio(market, book)
    # AAPL cost 40 for ten shares and closes at 9. NONE has no price: neither the file's value nor its cost counts.
    assert found["gain"] == dict(percent=125, amount=50, cost=40, counted=1, holdings=2)
    apple, none = found["holdings"]
    assert (apple["symbol"], apple["average"], apple["price"], apple["value"], apple["gain"]) == ("AAPL", 4, 9, 90, 125)
    assert apple["change"] == -10 and apple["versus"] == -20 and apple["since"] is None
    assert (none["symbol"], none["average"], none["price"], none["gain"], none["change"]) == ("NONE", 20, None, None, None)
    assert found["cost_level"] is None, "not every price is known"


@pytest.mark.parametrize("cash, level", [("0", -60), ("100", -30)])
def test_the_cost_of_an_import_is_a_level_on_the_line(market, cash, level):
    """Ten shares were worth 100 at the start of the range and cost 40. Cash counts the same on both sides."""
    book = make_book(market, cash, IMPORT)
    imported(market, book, at(date(2026, 12, 9)))
    assert portfolio(market, book)["cost_level"] == level
    trade(market, book, at(date(2026, 12, 10)), "AAPL", -1, 12)
    assert portfolio(market, book)["cost_level"] is None, "what was sold has a cost too, and it is not in the average"


def test_an_import_before_the_range_assumes_nothing(market):
    book = make_book(market, "0", IMPORT)
    imported(market, book, at(date(2026, 11, 2)))
    found = portfolio(market, book)
    assert found["assumed"] is None and found["lines"][0]["change"] == -10
    assert not any("all along" in note for note in found["notes"])


def test_only_the_import_a_portfolio_began_with_reaches_back(market):
    """Shares imported beside earlier trades arrive when they were imported."""
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    adjust(market, book, ("AAPL", 50, "12", "mark"), at(date(2026, 12, 10)))
    found = portfolio(market, book)
    assert found["assumed"] is None and found["start"] == close_of(date(2026, 12, 7))


def test_holdings_imported_into_an_empty_portfolio_reach_back_too(market):
    book = make_book(market, "100")
    adjust(market, book, ("AAPL", 10, "12", "mark"), at(date(2026, 12, 10)))
    found = portfolio(market, book)
    assert found["assumed"] == moment(date(2026, 12, 10), 12) and found["start"] == close_of(date(2026, 11, 13))
    assert found["lines"][0]["change"] == -5, "100 in cash and 100 in AAPL, which lost 10 %"


def adjust(db, book, *items):
    """Imported changes to a portfolio, as the preview saves them: (symbol, quantity, price, source), then the time."""
    *items, when = items
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("PRAGMA foreign_keys=OFF")
        for symbol, quantity, price, source in items:
            c.execute("""INSERT INTO portfolio_adjustments (book,batch,symbol,quantity,price,value,basis,source,equity_value,
                         last_order,applied_at) VALUES (?,'b',?,?,?,'0','0',?,'0',0,?)""",
                      (book, symbol, quantity, price, source, when))
            settle(c, book, symbol, quantity, 0)


def test_later_imports_are_not_a_gain(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    adjust(market, book, ("AAPL", 50, "12", "mark"), ("TINY", 100, "5", "csv"), at(date(2026, 12, 10)))
    found = portfolio(market, book)
    mine = changes(found["lines"][0])
    assert mine[date(2026, 12, 10)] == mine[date(2026, 12, 11)] == 10, "1100 became 2200 without a gain"
    assert mine[date(2026, 12, 14)] == pytest.approx(110 * (2200 - 300) / 2200 - 100, abs=.001)
    assert found["estimated"] == 5, "TINY has no closes, so every point since the import is an estimate"
    assert "No closing prices for TINY: the last known price or cost stands in." in found["notes"]


def test_every_portfolio_together(market):
    first, second = make_book(market, name="One"), make_book(market, "0", "Symbol,Quantity,Value $,Cost Basis\nAAPL,100,900,40\n", "Two")
    make_book(market, name="Empty")
    trade(market, first, at(date(2026, 12, 8)), "AAPL", 50, 10)
    imported(market, second, at(date(2026, 12, 10)))
    found = portfolio(market, "all")
    mine = changes(found["lines"][0])
    # The second one counts from the start with 100 shares at 10. The first one's 1,000 arrives on Dec 7 without a gain.
    assert mine[date(2026, 12, 8)] == 0 and mine[date(2026, 12, 9)] == mine[date(2026, 12, 11)] == 15, "150 shares gain 2 each"
    assert mine[date(2026, 12, 14)] == -7.5, "150 shares lose 1 each of 2,000"
    assert found["assumed"] == moment(date(2026, 12, 10), 12)
    assert [(row["symbol"], row["quantity"]) for row in found["holdings"]] == [("AAPL", 150)]
    assert any(note.startswith("Without ") and "Empty" in note for note in found["notes"])


def test_options_count_at_their_recorded_bid(market):
    book, code = make_book(market), "AAPL270115C00010000"
    with closing(sqlite3.connect(market)) as c, c:
        c.execute("INSERT INTO tickets VALUES ('t',?,?,'BUY',2,'1.50','filled',?,NULL)", (book, code, at(date(2026, 12, 8))))
        c.execute("INSERT INTO tickets VALUES ('u',?,?,'BUY',9,'1.50','cancelled',?,NULL)", (book, code, at(date(2026, 12, 8))))
        c.execute("INSERT INTO contracts VALUES (?,?,2,'300','2.00',?)", (book, code, at(date(2026, 12, 9), 15)))
        settle(c, book, "AAPL", 0, 300)
    found = portfolio(market, book)
    assert changes(found["lines"][0])[date(2026, 12, 8)] == 0 and changes(found["lines"][0])[date(2026, 12, 9)] == 10
    assert "Options count at their last recorded bid." in found["notes"]
    assert found["estimated"] == 4, "the entry day has only the fill, and from Dec 14 on the bid of Dec 9 is old"


def test_a_lost_portfolio_is_minus_one_hundred_percent(market):
    book, code = make_book(market, "100"), "AAPL261211C00010000"
    with closing(sqlite3.connect(market)) as c, c:
        c.execute("INSERT INTO tickets VALUES ('t',?,?,'BUY',1,'1.00','filled',?,NULL)", (book, code, at(date(2026, 12, 8))))
        c.execute("INSERT INTO contracts VALUES (?,?,1,'100','0',?)", (book, code, at(date(2026, 12, 11), 15)))
        settle(c, book, "AAPL", 0, 100)
    line = portfolio(market, book)["lines"][0]
    assert line["change"] == -100 and line["drawdown"] == -100


def test_missing_records_are_named(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    with closing(sqlite3.connect(market)) as c, c:
        c.execute("UPDATE paper_accounts SET cash='900' WHERE id=?", (book,))
    assert "Some records of Mine are missing, so this return is not exact." in portfolio(market, book)["notes"]
    # A lost deposit must not turn the return around: it stops at -100 %.
    trade(market, book, at(date(2026, 12, 11)), "AAPL", 500, 12)
    line = portfolio(market, book)["lines"][0]
    assert line["change"] == -100 and min(changes(line).values()) == -100


def test_old_prices_of_a_holding_are_named(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "OLDIE", 50, 10)
    daily(market, "OLDIE", steps(date(2025, 12, 1), (date(2025, 12, 1), 10), last=date(2026, 12, 14)), complete=False)
    assert "Prices of OLDIE may be old. Schwab login required." in portfolio(market, book)["notes"]


def test_the_line_ends_where_every_holding_has_a_price(temp_db, monkeypatch):
    """During the day a held stock may be five minutes behind the index."""
    opened = int(session_bounds(date(2026, 12, 16))[0].timestamp() * 1000)
    now = [opened + 32 * MINUTE]
    for symbol in ("SPY", "AAPL"):
        history.upsert_bars(temp_db, [bar(symbol, "5m", opened + step * 5 * MINUTE, 100 + step) for step in range(-1, 8)])
    book = make_book(temp_db)
    trade(temp_db, book, at(date(2026, 12, 15)), "AAPL", 5, 100)
    first = portfolio(temp_db, book, "1D", now=now[0])
    # A minute later the index has a new bar and the held stock is still remembered from before.
    compare._cache.update({key: (0, None) for key in compare._cache if key[1] == "SPY"})
    second = portfolio(temp_db, book, "1D", now=now[0] + 8 * MINUTE)
    assert first["lines"][0]["points"][-1][0] == second["lines"][0]["points"][-1][0] == second["lines"][1]["points"][-1][0]


def test_unreadable_records_are_not_an_empty_portfolio(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 5, 10)
    with closing(sqlite3.connect(market)) as c, c:
        c.execute("UPDATE paper_fills SET price='x'")
    assert portfolio(market, book)["message"] == "The records of this portfolio could not be read."


def test_portfolios_without_a_return_say_why(market, monkeypatch):
    book = make_book(market)
    assert "no trades or imported holdings yet" in portfolio(market, book)["message"]
    trade(market, book, at(date(2026, 12, 16), 19, 30), "AAPL", 1, 10)
    late = portfolio(market, book)
    assert late["message"].startswith("No closing price since") and late["lines"] == []
    with pytest.raises(LookupError):
        portfolio(market, book, profile="00000000-0000-4000-8000-0000000000ff")
    monkeypatch.setattr(compare, "MAX_EVENTS", 0)
    assert "more trades" in portfolio(market, book)["message"]
    monkeypatch.setattr(compare, "MAX_EVENTS", 10)
    monkeypatch.setattr(compare, "MAX_HELD", 0)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 1, 10)
    assert "up to 0 stocks" in portfolio(market, book)["message"]


def test_no_index_no_comparison(temp_db):
    book = make_book(temp_db)
    assert portfolio(temp_db, book)["message"].startswith("Schwab login required")


def test_a_webull_paper_account_uses_its_daily_values(market):
    book, other = make_book(market, name="Webull"), make_book(market)
    trade(market, other, at(date(2026, 12, 8)), "AAPL", 50, 10)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 90, 10)
    with closing(sqlite3.connect(market)) as c, c:
        c.execute("INSERT INTO sandbox_book VALUES (?,'f','{}')", (book,))
        for day, value in ((date(2026, 12, 9), 1000), (date(2026, 12, 10), 1100), (date(2026, 12, 16), 990)):
            c.execute("""INSERT INTO standing_portfolio_days (book,session,started_at,baseline,equity,peak)
                         VALUES (?,?,'',900,?,2000)""", (book, day.isoformat(), str(value)))
    found = portfolio(market, book)
    assert changes(found["lines"][0]) == {date(2026, 12, 9): 0, date(2026, 12, 10): 10, date(2026, 12, 16): -1}
    assert found["lines"][1]["change"] == round((110 / 105 - 1) * 100, 4)
    opened = int(session_bounds(date(2026, 12, 16))[0].timestamp() * 1000)
    history.upsert_bars(market, [bar("SPY", "5m", opened + step * 5 * MINUTE, 100) for step in range(3)])
    assert portfolio(market, book, "1D")["message"] == "Webull paper accounts have one value per day. Choose 1M or longer."
    together = portfolio(market, "all")
    assert any("Without Webull: Webull paper accounts" in note for note in together["notes"])
    assert together["lines"][0]["change"] == -5


# ---------------------------------------------------------------------------- routes

@pytest.fixture
def http(market, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=market), raising=False)
    monkeypatch.setattr(history, "now_ms", lambda: NOW)
    auth._failures.clear()
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


def test_routes_check_their_input(http, market):
    assert http.get("/api/compare?symbols=aapl, spy,AAPL&range=1M").json()["lines"][0]["key"] == "AAPL"
    for query in ("symbols=", "symbols=A,B,C,D,E,F,G", "symbols=AA$", "symbols=SPY&range=2Y"):
        assert http.get("/api/compare?" + query).status_code == 422, query
    own = f"profile={DEFAULT_PROFILE_ID}"
    book = make_book(market)
    assert http.get(f"/api/compare/portfolio?book={book}&{own}&range=1M").status_code == 200
    for query, status in ((f"book=nope&{own}", 422), (f"book={book}", 422), (f"book={book}&{own}&benchmarks=AAPL", 422),
                          (f"book={DEFAULT_PROFILE_ID}&{own}", 404)):
        assert http.get("/api/compare/portfolio?" + query).status_code == status, query


def test_routes_refuse_other_sites_and_live_requests(http):
    for url in ("/api/compare?symbols=SPY", f"/api/compare/portfolio?book=all&profile={DEFAULT_PROFILE_ID}"):
        assert http.get(url, headers={"Origin": "https://example.com"}).status_code == 403
        assert http.get(url, headers={"X-Bullward-Environment": "live"}).status_code == 409


def test_a_protected_profile_needs_its_own_sign_in(http, market):
    body = {"display_name": "Owner", "login": "owner-user", "password": "Rudder!Lake7"}
    owner = http.post("/api/auth/sign-up", json=body).json()["account"]["id"]
    with closing(sqlite3.connect(market)) as c:
        [book] = c.execute("SELECT id FROM paper_portfolios WHERE profile_id=?", (owner,)).fetchone()
    urls = [f"/api/compare/portfolio?book={one}&profile={owner}" for one in (book, "all")]
    assert [http.get(url).status_code for url in urls] == [200, 200]
    http.post("/api/auth/sign-out")
    assert [http.get(url).status_code for url in urls] == [401, 401]
    # Naming another profile does not open the book either.
    assert http.get(f"/api/compare/portfolio?book={book}&profile={DEFAULT_PROFILE_ID}").status_code == 401
    http.post("/api/auth/sign-up", json={**body, "login": "other-user"})
    assert [http.get(url).status_code for url in urls] == [403, 403]


def test_the_comparison_writes_nothing_of_a_portfolio(market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)

    def dump():
        with closing(sqlite3.connect(market)) as c:
            return [line for line in c.iterdump() if "history_" not in line]
    before = dump()
    portfolio(market, book)
    portfolio(market, "all", "YTD")
    assert dump() == before


def test_the_shared_schwab_client_has_the_budget_fields():
    client = schwab.SchwabClient()
    assert client.limiter.remaining == schwab.RATE_LIMIT and client.limiter.kept == 0
