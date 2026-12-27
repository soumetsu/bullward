"""Constructed prices and two constructed portfolios for the SmokeTest's index comparison and holdings check (Prompts 89, 92).

Saved bars cover every range up to now, so the comparison never needs Schwab. The browser compares what it shows with
these known results: over a range the portfolio doubles its one stock while the S&P 500 fund gains less."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import sqlite3

from backend import history
from backend.paper import transaction
from backend.timeframes import EASTERN, session_bounds
from backend.workspace import DEFAULT_PROFILE_ID, PortfolioCreate, create_portfolio, delete_portfolio

NAME, IMPORTED = "Compared desk", "Kept desk"
# Average prices of 80, 500 and 100: far below, close to and far above today's.
HOLDINGS = "Symbol,Quantity,Value $,Cost Basis\nAAPL,100,20000,8000\nQQQ,10,5000,5000\nIWM,50,9500,20000\nGONE,5,100,250\n"
# Daily growth, first price.
PRICES = {"SPY": (.0004, 500), "QQQ": (.0007, 420), "DIA": (.0002, 390), "IWM": (-.0002, 210), "AAPL": (.0010, 150)}


def _bars(symbol, interval, sessions, now):
    growth, price = PRICES[symbol]
    for index, (day, (opened, closed)) in enumerate(sessions):
        base = price * (1 + growth) ** index * (1 + .012 * ((index * 5) % 7 - 3) / 3)
        if interval == "1d":
            yield int(datetime.combine(day, datetime.min.time(), EASTERN).timestamp() * 1000), base
            continue
        step = timedelta(milliseconds=history.INTERVAL_MS[interval])
        count = 0
        while opened + step <= min(closed, now - 2 * step):
            yield int(opened.timestamp() * 1000), base * (1 + growth * count / 20)
            opened, count = opened + step, count + 1


def seed_prices(database, now=None):
    now = now or datetime.now(UTC)
    today, sessions = now.astimezone(EASTERN).date(), []
    for back in range(400, -1, -1):
        day = today - timedelta(days=back)
        if (bounds := session_bounds(day)) and bounds[0] < now:
            sessions.append((day, bounds))
    end = int(now.timestamp() * 1000)
    for symbol in PRICES:
        for interval in ("1d", "15m", "5m"):
            days = sessions if interval == "1d" else sessions[-9:]
            if interval == "1d" and history.completion_cutoff("1d", end) <= int(days[-1][1][0].timestamp() * 1000):
                days = days[:-1]        # today's daily bar is not final yet
            bars = [dict(symbol=symbol, interval=interval, ts_ms=at, open=price, high=price * 1.002, low=price * .998,
                         close=round(price, 4), volume=1000, session="regular", source="schwab", adjusted=True)
                    for at, price in _bars(symbol, interval, days, now)]
            start = int((now - timedelta(days=420)).timestamp() * 1000)
            # Covered beyond now: a slow run must not ask Schwab for a bar that ended meanwhile.
            history.store_fetch(database, symbol, interval, "schwab", bars, (start, end + 86_400_000), end)


def add_portfolio(database, now=None):
    """$10,000, of which $9,000 bought AAPL at its close 40 sessions ago."""
    with closing(sqlite3.connect(database)) as c:
        day, price = c.execute("""SELECT ts_ms, close FROM history_bars WHERE symbol='AAPL' AND interval='1d'
                                  ORDER BY ts_ms DESC LIMIT 1 OFFSET 40""").fetchone()
    book = create_portfolio(database, DEFAULT_PROFILE_ID, PortfolioCreate(name=NAME, symbol="AAPL"),
                            starting_cash=Decimal(10_000))["id"]
    bought = session_bounds(datetime.fromtimestamp(day / 1000, UTC).astimezone(EASTERN).date())[1] - timedelta(minutes=5)
    shares, at = int(9000 / price), bought.isoformat(timespec="microseconds")
    with transaction(database) as c:
        seen = c.execute("SELECT id FROM observations ORDER BY id LIMIT 1").fetchone()[0]
        order = c.execute("""INSERT INTO paper_orders (account_id,request_id,symbol,action,side,requested_quantity,quantity,
                             submitted_at,after_id,status) VALUES (?,'smoke-compare','AAPL','buy','buy',?,?,?,?,'filled')""",
                          (book, str(shares), shares, at, seen)).lastrowid
        c.execute("INSERT INTO paper_fills VALUES (?,?,?,?)", (order, seen, str(price), at))
        account = c.execute("SELECT symbol FROM paper_accounts WHERE id=?", (book,)).fetchone()[0]
        c.execute("UPDATE paper_accounts SET cash=? WHERE id=?", (str(10_000 - shares * Decimal(str(price))), book))
        if account == "AAPL":
            c.execute("UPDATE paper_accounts SET shares=? WHERE id=?", (shares, book))
        else:
            c.execute("INSERT INTO paper_positions VALUES (?,'AAPL',?,'9000')", (book, shares))
    return {"book": book, "profile": DEFAULT_PROFILE_ID}


def import_portfolio(database):
    """A holdings file imported ten sessions ago at noon, with $1,000 beside it."""
    book = create_portfolio(database, DEFAULT_PROFILE_ID, PortfolioCreate(name=IMPORTED, symbol="AAPL", holdings_csv=HOLDINGS),
                            starting_cash=Decimal(1000))["id"]
    with closing(sqlite3.connect(database)) as c, c:
        [day] = c.execute("""SELECT ts_ms FROM history_bars WHERE symbol='AAPL' AND interval='1d'
                             ORDER BY ts_ms DESC LIMIT 1 OFFSET 10""").fetchone()
        when = (datetime.fromtimestamp(day / 1000, UTC) + timedelta(hours=12)).isoformat(timespec="microseconds")
        c.execute("UPDATE opening_positions SET imported=? WHERE book=?", (when, book))
    return {"book": book, "profile": DEFAULT_PROFILE_ID}


def remove_portfolio(database):
    with closing(sqlite3.connect(database)) as c:
        books = [book for [book] in c.execute("SELECT id FROM paper_portfolios WHERE name IN (?,?)", (NAME, IMPORTED))]
    for book in books:
        delete_portfolio(database, DEFAULT_PROFILE_ID, book)
    return {"removed": books}


async def explain_holdings(payload, *, name, **_):
    """Stands in for OpenAI in the holdings check. One sentence invents a figure and must not reach the page."""
    assert name == "holdings_review", name
    first = next((row["index"] for row in payload["holdings"] if row["status"] in ("review", "watch")), 0)
    return "fixture-explainer", json.dumps(dict(
        summary="Most of this account follows large technology companies. It should gain 987% soon. Look at the weakest holding first.",
        notes=[dict(index=first, note="Check whether the reason you bought it still holds.")]))
