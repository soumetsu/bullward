"""Local profiles and metadata for independently simulated portfolios."""

from contextlib import closing
from datetime import UTC, datetime, time
from decimal import Decimal
import sqlite3
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, StringConstraints

from .live_feed import SYMBOL
from .observations import SOURCE, initialize_database
from .paper import LIVE_BOOK, STARTING_CASH, _price, initialize_paper, stamp, transaction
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


def _add_portfolio(connection, profile_id, settings, book):
    connection.execute(
        "INSERT OR IGNORE INTO paper_accounts (id, symbol, cash) VALUES (?, ?, ?)",
        (book, SYMBOL, STARTING_CASH),
    )
    return dict(connection.execute(
        """INSERT INTO paper_portfolios (id, profile_id, name, symbol)
           VALUES (?, ?, ?, ?) RETURNING *""",
        (book, profile_id, settings.name, settings.symbol),
    ).fetchone())


def initialize_workspace(db_path):
    if db_path.exists():
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            if reader.execute("SELECT 1 FROM sqlite_master WHERE name = 'paper_portfolios'").fetchone():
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
                name TEXT NOT NULL, symbol TEXT NOT NULL
            )
        """)
        connection.execute(
            "INSERT OR IGNORE INTO workstation_profiles VALUES (?, ?, ?, ?)",
            (DEFAULT_PROFILE_ID, "Default", "●", ""),
        )
        if not connection.execute("SELECT 1 FROM paper_portfolios WHERE id = ?", (LIVE_BOOK,)).fetchone():
            _add_portfolio(connection, DEFAULT_PROFILE_ID, PortfolioSettings(name="Default"), LIVE_BOOK)


def _market_price(connection, before=None):
    cutoff = int(before.timestamp() * 1000) if before else 2**63 - 1
    rows = connection.execute(
        """SELECT o.source_time_ms, o.source_message_json ->> '$.price' AS price
           FROM observations o WHERE o.ticker = ? AND o.source = ? AND o.source_time_ms < ?
             AND (o.source_event_id IS NULL OR NOT EXISTS (
                 SELECT 1 FROM observations r
                 WHERE r.source = o.source AND r.ticker = o.ticker AND r.source_event_id = o.source_event_id
                   AND r.revision_of_id = o.id
             ))
           ORDER BY o.source_time_ms DESC, o.id DESC""",
        (SYMBOL, SOURCE, cutoff),
    )
    for row in rows:
        if (price := _price(row["price"])) is not None:
            time_at_price = datetime.fromtimestamp(row["source_time_ms"] / 1000, UTC)
            return price, time_at_price
    return None, None


def _portfolio_balances(connection, portfolio, price, previous_price, day_start):
    shares = portfolio["shares"]
    cash = Decimal(portfolio["cash"])
    mark = price or (Decimal(portfolio["cost_basis"]) / shares if shares else Decimal(0))
    value = cash + shares * mark
    change = Decimal(0)
    if shares and price is not None and day_start:
        previous = connection.execute(
            """SELECT p.cash, p.shares FROM paper_fills f
               JOIN paper_orders o ON o.id = f.order_id
               JOIN paper_pnl p ON p.account_id = o.account_id
                 AND p.event = 'Fill' AND p.event_key = CAST(o.id AS TEXT)
               WHERE o.account_id = ? AND f.executed_at < ?
               ORDER BY f.executed_at DESC, f.order_id DESC LIMIT 1""",
            (portfolio["id"], stamp(day_start)),
        ).fetchone()
        if previous is None:
            baseline = Decimal(STARTING_CASH)
        elif previous["shares"] and previous_price is None:
            baseline = None
        else:
            baseline = Decimal(previous["cash"]) + previous["shares"] * (previous_price or 0)
        if baseline:
            change = (value - baseline) / baseline * 100
    result = dict(portfolio)
    del result["cost_basis"]
    return {**result, "value": str(value), "day_change_percent": float(round(change, 4))}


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
        price = previous_price = day_start = None
        if any(row["shares"] for row in portfolios):
            price, observed_at = _market_price(reader)
            if observed_at:
                day_start = datetime.combine(observed_at.astimezone(EASTERN).date(), time.min, EASTERN)
                previous_price, _ = _market_price(reader, day_start)
                day_start = day_start.astimezone(UTC)
        summaries = [_portfolio_balances(reader, row, price, previous_price, day_start) for row in portfolios]
    return {"default_profile_id": DEFAULT_PROFILE_ID, "profiles": profiles, "portfolios": summaries}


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


def create_portfolio(db_path, profile_id, settings):
    initialize_workspace(db_path)
    with transaction(db_path) as connection:
        if not connection.execute("SELECT 1 FROM workstation_profiles WHERE id = ?", (profile_id,)).fetchone():
            raise LookupError("Profile not found.")
        return _add_portfolio(connection, profile_id, settings, str(uuid4()))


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
