"""Local profiles and metadata for independently simulated portfolios."""

from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import sqlite3
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, StringConstraints

from .live_feed import SYMBOL
from .observations import initialize_database
from .overview import latest_mark, market_session
from .paper import LIVE_BOOK, STARTING_CASH, holdings as open_positions, initialize_paper, stamp, transaction
from .timeframes import EASTERN


DEFAULT_PROFILE_ID = "00000000-0000-4000-8000-000000000001"
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]
Icon = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]


class ProfileSettings(BaseModel):
    name: Name
    avatar: Icon = "●"
    bio: Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)] = ""


class PortfolioSettings(BaseModel):
    name: Name
    symbol: Icon = "◆"


class PortfolioCreate(PortfolioSettings):
    starting_cash: Annotated[Decimal, Field(ge=0, le=1_000_000_000, decimal_places=2)] = Decimal(STARTING_CASH)


class Contribution(BaseModel):
    amount: Annotated[Decimal, Field(gt=0, le=1_000_000_000, decimal_places=2)]
    request_id: UUID


def _add_portfolio(connection, profile_id, settings, book, starting_cash=STARTING_CASH):
    starting_cash = str(starting_cash)
    connection.execute(
        "INSERT OR IGNORE INTO paper_accounts (id, symbol, cash) VALUES (?, ?, ?)",
        (book, SYMBOL, starting_cash),
    )
    return dict(connection.execute(
        """INSERT INTO paper_portfolios (id, profile_id, name, symbol, starting_cash)
           VALUES (?, ?, ?, ?, ?) RETURNING *""",
        (book, profile_id, settings.name, settings.symbol, starting_cash),
    ).fetchone())


def initialize_workspace(db_path):
    if db_path.exists():
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            if reader.execute("SELECT 1 FROM sqlite_master WHERE name = 'portfolio_contributions'").fetchone():
                return
    initialize_database(db_path)
    initialize_paper(db_path)
    with transaction(db_path) as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS workstation_profiles (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, avatar TEXT NOT NULL, bio TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS paper_portfolios (
                id TEXT PRIMARY KEY REFERENCES paper_accounts(id),
                profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
                name TEXT NOT NULL, symbol TEXT NOT NULL, starting_cash TEXT NOT NULL DEFAULT '1000'
            )
        """)
        if "starting_cash" not in {row["name"] for row in connection.execute("PRAGMA table_info(paper_portfolios)")}:
            connection.execute("ALTER TABLE paper_portfolios ADD COLUMN starting_cash TEXT NOT NULL DEFAULT '1000'")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_contributions (
                portfolio_id TEXT NOT NULL REFERENCES paper_portfolios(id),
                request_id TEXT NOT NULL, amount TEXT NOT NULL, added_at TEXT NOT NULL,
                PRIMARY KEY (portfolio_id, request_id)
            )
        """)
        connection.execute(
            "INSERT OR IGNORE INTO workstation_profiles VALUES (?, ?, ?, ?)",
            (DEFAULT_PROFILE_ID, "Default", "●", ""),
        )
        if not connection.execute("SELECT 1 FROM paper_portfolios WHERE id = ?", (LIVE_BOOK,)).fetchone():
            _add_portfolio(connection, DEFAULT_PROFILE_ID, PortfolioSettings(name="Default"), LIVE_BOOK)


def _portfolio_balances(connection, portfolio, marks, day_start):
    positions = list(open_positions(connection, portfolio["id"]))
    cash = Decimal(portfolio["cash"])
    value = cash
    estimated = False
    for item in positions:
        mark = marks(item["symbol"])[0]
        estimated |= mark is None
        value += mark * item["shares"] if mark else Decimal(item["cost_basis"])
    starting = Decimal(portfolio["starting_cash"])
    contributions = connection.execute(
        "SELECT amount, added_at FROM portfolio_contributions WHERE portfolio_id = ?",
        (portfolio["id"],),
    ).fetchall()
    added = sum((Decimal(row["amount"]) for row in contributions), Decimal(0))
    total_funded = starting + added
    change = delta = None
    if positions and day_start:
        cutoff = stamp(day_start)
        funding = sum(Decimal(row["amount"]) for row in contributions if row["added_at"] >= cutoff)
        baseline = total_funded - funding
        previous = {}
        for row in connection.execute("""
            SELECT o.symbol, p.shares, f.price, o.side, o.quantity FROM paper_orders o
            JOIN paper_fills f ON f.order_id=o.id
            JOIN paper_pnl p ON p.account_id=o.account_id AND p.event='Fill' AND p.event_key=CAST(o.id AS TEXT)
            WHERE o.account_id=? AND f.executed_at<? ORDER BY f.executed_at, o.id""", (portfolio["id"], cutoff)):
            baseline += Decimal(row["price"]) * row["quantity"] * (1 if row["side"] == "sell" else -1)
            previous[row["symbol"]] = row["shares"]
        for ticker, quantity in previous.items():
            if quantity:
                prior = latest_mark(connection, ticker, day_start, regular=True)[0]
                if prior is None:
                    break
                baseline += prior * quantity
        else:
            if not estimated:
                delta = value - baseline - funding
                change = delta / baseline * 100 if baseline else None
    elif not positions:
        change = delta = Decimal(0)
    result = dict(portfolio)
    del result["cost_basis"]
    result["positions"] = [dict(symbol=p["symbol"], shares=p["shares"]) for p in positions]
    result["estimated"] = estimated
    return {**result, "value": str(value), "extra_funds": str(added),
            "total_contributed": str(total_funded), "gain_loss": str(value - total_funded),
            "day_change": str(delta) if delta is not None else None,
            "day_change_percent": float(round(change, 4)) if change is not None else None}


def workspace(db_path):
    initialize_workspace(db_path)
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader, reader:
        reader.row_factory = sqlite3.Row
        reader.execute("BEGIN")
        profiles = [dict(row) for row in reader.execute("SELECT * FROM workstation_profiles ORDER BY rowid")]
        portfolios = reader.execute(
            """SELECT p.*, a.symbol AS ticker, a.cash, a.shares, a.cost_basis
               FROM paper_portfolios p JOIN paper_accounts a ON a.id = p.id ORDER BY p.rowid"""
        ).fetchall()
        now = datetime.now(UTC)
        price, observed_at, session, kind = latest_mark(reader, SYMBOL, now)
        previous_price = previous_at = day_start = None
        if observed_at:
            local = (observed_at - (timedelta(minutes=1) if kind == "minute close" else timedelta())).astimezone(EASTERN)
            day = local.date() + timedelta(days=int(session == "OVN" and local.hour >= 20))
            day_start = datetime.combine(day, time.min, EASTERN).astimezone(UTC)
            previous_price, previous_at, _, _ = latest_mark(reader, SYMBOL, day_start, regular=True)
        market = dict(symbol=SYMBOL, session=market_session(now), now=now.isoformat(),
                      price=float(price) if price else None, price_session=session, kind=kind,
                      observed_at=observed_at.isoformat() if observed_at else None,
                      previous=float(previous_price) if previous_price else None,
                      previous_at=previous_at.isoformat() if previous_at else None)
        cache = {SYMBOL: (price, observed_at)}
        def marks(ticker):
            if ticker not in cache:
                cache[ticker] = latest_mark(reader, ticker, now)[:2]
            return cache[ticker]

        summaries = [_portfolio_balances(reader, row, marks, day_start) for row in portfolios]
        holdings = {}
        for book in summaries:
            for item in book["positions"]:
                ticker = item["symbol"]
                mark, when = marks(ticker)
                holdings.setdefault(ticker, dict(symbol=ticker, shares=0, price=float(mark) if mark else None,
                                                 observed_at=when.isoformat() if when else None))
                holdings[ticker]["shares"] += item["shares"]
    return {"default_profile_id": DEFAULT_PROFILE_ID, "profiles": profiles, "portfolios": summaries,
            "market": market, "holdings": list(holdings.values())}


def create_profile(db_path, settings):
    initialize_workspace(db_path)
    with transaction(db_path) as connection:
        profile_id = str(uuid4())
        profile = connection.execute(
            "INSERT INTO workstation_profiles VALUES (?, ?, ?, ?) RETURNING *",
            (profile_id, settings.name, settings.avatar, settings.bio),
        ).fetchone()
        _add_portfolio(connection, profile_id, PortfolioSettings(name="Default"), str(uuid4()))
        return dict(profile)


def update_profile(db_path, profile_id, settings):
    initialize_workspace(db_path)
    with transaction(db_path) as connection:
        profile = connection.execute(
            "UPDATE workstation_profiles SET name = ?, avatar = ?, bio = ? WHERE id = ? RETURNING *",
            (settings.name, settings.avatar, settings.bio, profile_id),
        ).fetchone()
        if profile is None:
            raise LookupError("Profile not found.")
        return dict(profile)


def create_portfolio(db_path, profile_id, settings, *, starting_cash=STARTING_CASH):
    initialize_workspace(db_path)
    with transaction(db_path) as connection:
        if not connection.execute("SELECT 1 FROM workstation_profiles WHERE id = ?", (profile_id,)).fetchone():
            raise LookupError("Profile not found.")
        return _add_portfolio(connection, profile_id, settings, str(uuid4()), starting_cash)


def add_contribution(db_path, profile_id, book, contribution):
    initialize_workspace(db_path)
    with transaction(db_path) as connection:
        portfolio = connection.execute(
            """SELECT a.cash FROM paper_portfolios p JOIN paper_accounts a ON a.id = p.id
               WHERE p.id = ? AND p.profile_id = ?""", (book, profile_id),
        ).fetchone()
        if portfolio is None:
            raise LookupError("Portfolio not found.")
        request_id = str(contribution.request_id)
        previous = connection.execute(
            "SELECT amount FROM portfolio_contributions WHERE portfolio_id = ? AND request_id = ?",
            (book, request_id),
        ).fetchone()
        if previous is not None:
            if Decimal(previous["amount"]) != contribution.amount:
                raise ValueError("This funding request was already used for a different amount.")
            return
        connection.execute("INSERT INTO portfolio_contributions VALUES (?, ?, ?, ?)",
                           (book, request_id, str(contribution.amount), stamp(datetime.now(UTC))))
        cash = Decimal(portfolio["cash"]) + contribution.amount
        connection.execute("UPDATE paper_accounts SET cash = ? WHERE id = ?", (str(cash), book))


def update_portfolio(db_path, profile_id, book, settings):
    initialize_workspace(db_path)
    with transaction(db_path) as connection:
        portfolio = connection.execute(
            """UPDATE paper_portfolios SET name = ?, symbol = ?
               WHERE profile_id = ? AND id = ? RETURNING *""",
            (settings.name, settings.symbol, profile_id, book),
        ).fetchone()
        if portfolio is None:
            raise LookupError("Portfolio not found.")
        return dict(portfolio)
