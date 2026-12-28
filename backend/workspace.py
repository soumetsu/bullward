"""Local profiles and metadata for independently simulated portfolios."""

from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import sqlite3
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, StringConstraints

from . import venues
from .database import migrate_database
from .live_feed import SYMBOL
from .overview import latest_mark, market_session
from .paper import LIVE_BOOK, STARTING_CASH, holdings as open_positions, imported_value, stamp, transaction
from .timeframes import EASTERN, session_bounds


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
    holdings_csv: str = Field(default="", max_length=2_000_000)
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
    migrate_database(db_path)


def _trading_day_start(now):
    """ET midnight (as UTC) of the trading date a daily change measures, from the exchange calendar (Prompt 87,
    R1 G8), never from the reference ticker's last print: a stale SPY mark must not anchor every portfolio to an
    old date. The overnight session from 20:00 ET rolls to the next date; weekends and holidays use the latest
    session date."""
    local = now.astimezone(EASTERN)
    day = local.date()
    if local.time() >= time(20) and market_session(now) == "OVN":
        day += timedelta(days=1)
    for _ in range(15):
        if session_bounds(day):
            break
        day -= timedelta(days=1)
    return datetime.combine(day, time.min, EASTERN).astimezone(UTC)


def _trading_day_bounds(now):
    """(activity start, price reference) for the daily change (Prompt 87, AC-11). The price reference is the
    trading date's ET midnight: the latest regular-session mark before it is the previous close. Activity (fills,
    imports, contributions) belongs to the trading date from the moment it began, which is 20:00 ET the evening
    before when an overnight session rolled into it, so the label and the ledger never disagree."""
    reference = _trading_day_start(now)
    eve = datetime.combine(reference.astimezone(EASTERN).date() - timedelta(days=1), time(20), EASTERN).astimezone(UTC)
    start = eve if eve <= now and market_session(eve) == "OVN" else reference
    return start, reference


def import_anchors(connection, book, opening=()):
    """{symbol: price, value, at, last_order} of the CSV price that values each holding. It values the holding until
    a newer market price exists; paper.imported_value replays the fills after ``last_order``. Only a holding imported at
    creation has the exact ``value`` of the file. A cost-only change keeps the holding's value. An import that moved
    shares at another price, above all one that removed the holding, ends the anchor: a later buy starts at its fill."""
    anchors = {r["symbol"]: dict(price=Decimal(r["value"]) / r["shares"], value=Decimal(r["value"]), at=r["imported"],
                                 last_order=0) for r in opening}
    for r in connection.execute("""SELECT symbol, quantity, price, source, applied_at, last_order
                                   FROM portfolio_adjustments WHERE book=? ORDER BY applied_at, id""", (book,)):
        if r["source"] == "csv" or (r["source"] == "basis" and not r["quantity"]):
            anchors[r["symbol"]] = dict(price=Decimal(r["price"]), value=None, at=r["applied_at"],
                                        last_order=r["last_order"])
        elif r["quantity"]:
            anchors.pop(r["symbol"], None)
    return anchors


def _references(opening, imports, cutoff):
    """{symbol: (price, from, last_order)} of the import that last moved shares before ``cutoff``. The next days' change
    starts at that price (paper.imported_value) unless a regular-session mark from ``from`` or later exists. A file
    price stands until a newer mark; an import at a market mark only until its own trading date has a regular mark."""
    found = {r["symbol"]: (Decimal(r["value"]) / r["shares"], datetime.fromisoformat(r["imported"]), 0)
             for r in opening}
    for r in imports:
        if r["applied_at"] < cutoff and r["quantity"]:
            at = datetime.fromisoformat(r["applied_at"])
            since = at if r["source"] == "csv" else _trading_day_bounds(at)[1]
            found[r["symbol"]] = Decimal(r["price"]), since, r["last_order"]
    return found


def market_price(anchor, mark, when):
    """The stored mark, or None when there is none or an import price is newer."""
    return None if mark is None or (anchor and when < datetime.fromisoformat(anchor["at"])) else mark


def _position_details(connection, book, marks):
    """Current equity positions of one local book, marked like the workspace cards.

    Returns (positions, details, opening, marked_value, estimated). Reads only open positions and import rows, never
    order or P&L history, so the All-portfolios view can reuse it cheaply.
    """
    positions = list(open_positions(connection, book))
    value = Decimal(0)
    estimated = False
    opening = {r["symbol"]: r for r in connection.execute(
        "SELECT * FROM opening_positions WHERE book=?", (book,))}
    anchors = import_anchors(connection, book, opening.values())
    details = []
    for item in positions:
        mark, when = marks(item["symbol"])
        anchor = anchors.get(item["symbol"])
        source = "recorded" if mark is not None else "unpriced"
        if anchor and market_price(anchor, mark, when) is None:
            source = "import"
            mark = anchor["price"]
            estimated = True
        basis = Decimal(item["cost_basis"])
        marked = mark * item["shares"] if mark is not None else None
        if source == "import":
            marked = imported_value(connection, book, item["symbol"], item["shares"], mark, anchor["last_order"])
            if anchor["value"] is not None and abs(marked - anchor["value"]) < Decimal("1E-8"):
                marked = anchor["value"]        # the file's exact amount, without the rounding of value / shares
            mark = marked / item["shares"]
        details.append(dict(symbol=item["symbol"], shares=item["shares"], basis=str(basis),
                            price=str(mark) if mark is not None else None, source=source,
                            observed_at=anchor["at"] if source == "import" else when.isoformat() if when else None,
                            value=str(marked) if marked is not None else None,
                            gain=str(marked - basis) if marked is not None else None))
        estimated |= marked is None
        value += marked if marked is not None else basis
    return positions, details, opening, value, estimated


def _portfolio_balances(connection, portfolio, marks, day_start, price_reference=None):
    positions, details, opening, marked_value, estimated = _position_details(connection, portfolio["id"], marks)
    value = Decimal(portfolio["cash"]) + marked_value
    starting = Decimal(portfolio["starting_cash"])
    contributions = connection.execute(
        "SELECT amount, added_at FROM portfolio_contributions WHERE portfolio_id = ?",
        (portfolio["id"],),
    ).fetchall()
    added = sum((Decimal(row["amount"]) for row in contributions), Decimal(0))
    imported_basis = sum((Decimal(r["basis"]) for r in opening.values()), Decimal(0))
    # CSV imports after creation move holdings in or out in kind, at the value they were displayed at.
    imports = connection.execute("""SELECT symbol, quantity, price, value, source, applied_at, last_order
                                    FROM portfolio_adjustments WHERE book=? ORDER BY applied_at, id""",
                                 (portfolio["id"],)).fetchall()
    imported_flow = sum((Decimal(row["value"]) for row in imports), Decimal(0))
    total_funded = starting + added + imported_basis + imported_flow
    book=portfolio["id"]
    options=venues.exists(connection,"contracts") and not venues.linked(connection,book)
    if options:
        latest=connection.execute("SELECT max(submitted) FROM tickets WHERE book=? AND status='filled'",(book,)).fetchone()[0]
        if latest:
            # AC2-8: the ticket's own trading date starts where the activity cutoff does (20:00 ET the evening before
            # after an overnight roll), not at calendar midnight.
            filled_at = datetime.fromisoformat(latest)
            start = _trading_day_bounds(filled_at if filled_at.tzinfo else filled_at.replace(tzinfo=UTC))[0]
            day_start=max(day_start or start,start)
        value+=sum(Decimal(r["mark"])*100*r["qty"] for r in connection.execute("SELECT mark,qty FROM contracts WHERE book=?",(book,)))
    change = delta = None
    since_import = bool(opening and (not day_start or any(r["imported"] >= stamp(day_start) for r in opening.values())))
    if since_import:
        baseline = starting + sum(Decimal(r["value"]) for r in opening.values())
        delta = value - baseline - added - imported_flow
        change = delta / baseline * 100 if baseline else None
    elif day_start:
        cutoff = stamp(day_start)
        funding = sum(Decimal(row["amount"]) for row in contributions if row["added_at"] >= cutoff)
        flow = sum(Decimal(row["value"]) for row in imports if row["applied_at"] >= cutoff)
        prior_distributions = (
            sum(
                (Decimal(str(row["total_amount"])) for row in connection.execute(
                    "SELECT total_amount FROM distributions WHERE book = ? AND credited_at IS NOT NULL AND credited_at < ?",
                    (book, cutoff),
                )),
                Decimal(0),
            )
            if venues.exists(connection, "distributions") else Decimal(0)
        )
        prior_options=venues.option_baseline(connection,book,cutoff) if options else 0
        baseline = starting + added - funding + prior_distributions + (prior_options or 0)
        previous, filled = {s: r["shares"] for s, r in opening.items()}, {}
        for row in connection.execute("""
            SELECT o.id, o.symbol, p.shares, f.price, o.side, o.quantity FROM paper_orders o
            JOIN paper_fills f ON f.order_id=o.id
            JOIN paper_pnl p ON p.account_id=o.account_id AND p.event='Fill' AND p.event_key=CAST(o.id AS TEXT)
            WHERE o.account_id=? AND f.executed_at<? ORDER BY +p.id""", (portfolio["id"], cutoff)):
            baseline += Decimal(row["price"]) * row["quantity"] * (1 if row["side"] == "sell" else -1)
            # In the order the fills were recorded: the clock can step back.
            previous[row["symbol"]], filled[row["symbol"]] = row["shares"], row["id"]
        today = set()
        for row in imports:
            if row["applied_at"] >= cutoff:
                today.add(row["symbol"])
            elif row["last_order"] >= filled.get(row["symbol"], 0):     # a later fill already counts the import
                previous[row["symbol"]] = previous.get(row["symbol"], 0) + row["quantity"]
        # A holding that came entirely from today's imports needs no market price: its flow has the same value.
        today = {ticker for ticker in today if not previous.get(ticker)}
        unknown = any(d["source"] != "recorded" and d["symbol"] not in today for d in details)
        references = _references(opening.values(), imports, cutoff)
        for ticker, quantity in previous.items():
            if quantity:
                prior, when = latest_mark(connection, ticker, price_reference or day_start, regular=True)[:2]
                if ticker in references and (prior is None or when < references[ticker][1]):
                    price, _, last_order = references[ticker]
                    baseline += imported_value(connection, book, ticker, quantity, price, last_order, cutoff)
                elif prior is None:
                    break
                else:
                    baseline += prior * quantity
        else:
            if not unknown and prior_options is not None:
                delta = value - baseline - funding - flow
                change = delta / baseline * 100 if baseline else None
    elif not positions and not (options and connection.execute("SELECT 1 FROM tickets WHERE book=?",(book,)).fetchone()):
        change = delta = Decimal(0)
    result = dict(portfolio)
    del result["cost_basis"]
    result["positions"] = [dict(symbol=p["symbol"], shares=p["shares"]) for p in positions]
    result["position_details"] = details
    result["opening_basis"] = str(imported_basis)
    result["opening_gain"] = str(sum((Decimal(r["value"]) - Decimal(r["basis"]) for r in opening.values()), Decimal(0)))
    result["estimated"] = estimated
    return {**result, "value": str(value), "extra_funds": str(added), "import_flow": str(imported_flow),
            "total_contributed": str(total_funded), "gain_loss": str(value - total_funded),
            "since_import": since_import, "day_change": str(delta) if delta is not None else None,
            "day_change_percent": float(round(change, 4)) if change is not None else None}


def _automations(reader, books, now):
    from .standing import lifecycle_state
    if not books or not venues.exists(reader, "paper_automation_runs"):
        return {}
    placeholders = ",".join("?" for _ in books)
    runs = reader.execute(f"""SELECT id,book,symbol,enabled,started_at,replay_start{_pause_column(reader)}
        FROM paper_automation_runs WHERE enabled=1 AND replay_start IS NULL AND book IN ({placeholders})""", books)
    has_symbols = venues.exists(reader, "run_symbols")
    automation = {}
    for run in runs:
        tickers = ([row[0] for row in reader.execute("SELECT ticker FROM run_symbols WHERE run=? ORDER BY ticker",
                                                     (run["id"],))] if has_symbols else [])
        automation[run["book"]] = {**lifecycle_state(run, now), "tickers": tickers or [run["symbol"]],
                                   "run_id": run["id"], "started_at": run["started_at"]}
    return automation


def _guided_plans(reader, books):
    if not books or not venues.exists(reader, "guided_plans"):
        return {}
    placeholders = ",".join("?" for _ in books)
    rows = reader.execute(
        f"""SELECT id, book, tier, status, drift_band_pct, rebalance_cadence
            FROM guided_plans
            WHERE book IN ({placeholders}) AND status <> 'archived'
            ORDER BY updated_at ASC, rowid ASC""",
        books,
    )
    return {row["book"]: dict(row) for row in rows}


def _pause_column(reader):
    return ",paused_at" if any(row[1] == "paused_at" for row in reader.execute(
        "PRAGMA table_info(paper_automation_runs)")) else ""


def workspace(db_path, *, profile_id=None, account_id=None):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader, reader:
        reader.row_factory = sqlite3.Row
        reader.execute("BEGIN")
        credential_profiles = {row[0] for row in reader.execute("SELECT profile_id FROM profile_credentials")}
        profiles = [dict(row) | {"has_credentials": row["id"] in credential_profiles}
                    for row in reader.execute("SELECT * FROM workstation_profiles ORDER BY rowid")]
        # An explicit scope comes from the browser API. A protected profile's directory entry stays visible
        # for sign-in, but its portfolios are returned only to the account holding the session.
        scope = profile_id if profile_id not in credential_profiles or account_id == profile_id else ""
        portfolios = reader.execute(
            """SELECT p.*, a.symbol AS ticker, a.cash, a.shares, a.cost_basis
               FROM paper_portfolios p JOIN paper_accounts a ON a.id = p.id"""
            + (" WHERE p.profile_id=?" if scope is not None else "") + " ORDER BY p.rowid",
            (scope,) if scope is not None else (),
        ).fetchall()
        now = datetime.now(UTC)
        price, observed_at, session, kind = latest_mark(reader, SYMBOL, now)
        day_start, price_reference = _trading_day_bounds(now)
        previous_price, previous_at, _, _ = latest_mark(reader, SYMBOL, price_reference, regular=True)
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

        summaries = [_portfolio_balances(reader, row, marks, day_start, price_reference) for row in portfolios]
        risks = {}
        if reader.execute("SELECT 1 FROM sqlite_master WHERE name='paper_risk'").fetchone():
            risks = dict(reader.execute("SELECT book,level FROM paper_risk"))
        automations = _automations(reader, [book["id"] for book in summaries], now)
        guided_plans = _guided_plans(reader, [book["id"] for book in summaries])
        counts = dict.fromkeys(("running", "waiting_open", "paused"), 0)
        holdings = {}
        for book in summaries:
            automation = book["automation"] = automations.get(book["id"])
            book["guided_plan"] = guided_plans.get(book["id"])
            paused = automation and automation["state"] == "paused"
            book["automated_symbols"] = automation["tickers"] if automation and not paused else []
            book["paused_symbols"] = automation["tickers"] if paused else []
            if automation:
                counts[automation["state"]] += 1
            book["risk_level"] = risks.get(book["id"], "balanced")
            venues.decorate(reader,book)
            for item in book["positions"]:
                if item["instrument"]=="OPTION":
                    continue
                ticker = item["symbol"]
                mark, when = marks(ticker)
                holdings.setdefault(ticker, dict(symbol=ticker, shares=0, price=float(mark) if mark else None,
                                                 observed_at=when.isoformat() if when else None))
                holdings[ticker]["shares"] += item["shares"]
    return {"default_profile_id": DEFAULT_PROFILE_ID, "profiles": profiles, "portfolios": summaries,
            "market": market, "holdings": list(holdings.values()), "portfolio_profile_id": profile_id,
            "automations_running": counts["running"], "automations_by_state": counts,
            "automations_total": sum(counts.values())}


def profile_positions(db_path, profile_id):
    """Open positions across every portfolio of one profile (read-only, no order or P&L history scans).

    Values use the same marks as `/api/workspace`: latest recorded price, import value until a newer price exists,
    last option mark for local contracts and the latest synced snapshot for a linked Webull paper account.
    """
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader, reader:
        reader.row_factory = sqlite3.Row
        reader.execute("BEGIN")
        if not reader.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (profile_id,)).fetchone():
            raise LookupError("Profile not found.")
        portfolios = reader.execute(
            "SELECT id, name, symbol FROM paper_portfolios WHERE profile_id=? ORDER BY rowid", (profile_id,)
        ).fetchall()
        moment = datetime.now(UTC)
        automations = _automations(reader, [portfolio["id"] for portfolio in portfolios], moment)
        cache = {}

        def marks(ticker):
            if ticker not in cache:
                cache[ticker] = latest_mark(reader, ticker, moment)[:2]
            return cache[ticker]

        items = []
        for portfolio in portfolios:
            book = {"id": portfolio["id"], "position_details": _position_details(reader, portfolio["id"], marks)[1]}
            venues.decorate(reader, book)
            account_type = "webull_paper" if book.get("webull") else "local_paper"
            for detail in book["position_details"]:
                if not detail.get("shares"):
                    continue  # A flat line is not an open position.
                basis = Decimal(str(detail.get("basis") or 0))
                value = Decimal(str(detail["value"])) if detail.get("value") is not None else basis
                gain = Decimal(str(detail["gain"])) if detail.get("gain") is not None else value - basis
                items.append({
                    "symbol": detail["symbol"], "shares": detail["shares"],
                    "instrument": detail.get("instrument", "EQUITY"), "price": detail.get("price"),
                    "observed_at": detail.get("observed_at"), "source": detail.get("source"),
                    "basis": str(basis), "value": str(value), "gain": str(gain),
                    "priced": detail.get("value") is not None,
                    "portfolio_id": portfolio["id"], "portfolio_name": portfolio["name"],
                    "portfolio_symbol": portfolio["symbol"], "account_type": account_type,
                    "automation": automations.get(portfolio["id"]),
                })
        value_total = sum((Decimal(item["value"]) for item in items), Decimal(0))
        basis_total = sum((Decimal(item["basis"]) for item in items), Decimal(0))
        return {
            "profile_id": profile_id,
            "portfolio_count": len(portfolios),
            "items": items,
            "totals": {
                "market_value": str(value_total),
                "cost_basis": str(basis_total),
                "open_pnl": str(value_total - basis_total),
            },
        }


def create_profile(db_path, settings):
    with transaction(db_path) as connection:
        profile_id = str(uuid4())
        profile = connection.execute(
            "INSERT INTO workstation_profiles VALUES (?, ?, ?, ?) RETURNING *",
            (profile_id, settings.name, settings.avatar, settings.bio),
        ).fetchone()
        _add_portfolio(connection, profile_id, PortfolioSettings(name="Default"), str(uuid4()))
        return dict(profile)


def update_profile(db_path, profile_id, settings):
    with transaction(db_path) as connection:
        profile = connection.execute(
            "UPDATE workstation_profiles SET name = ?, avatar = ?, bio = ? WHERE id = ? RETURNING *",
            (settings.name, settings.avatar, settings.bio, profile_id),
        ).fetchone()
        if profile is None:
            raise LookupError("Profile not found.")
        return dict(profile)


def create_portfolio(db_path, profile_id, settings, *, starting_cash=STARTING_CASH):
    with transaction(db_path) as connection:
        if not connection.execute("SELECT 1 FROM workstation_profiles WHERE id = ?", (profile_id,)).fetchone():
            raise LookupError("Profile not found.")
        created = _add_portfolio(connection, profile_id, settings, str(uuid4()), starting_cash)
        if getattr(settings, "holdings_csv", ""):
            from .lists import opening
            opening(connection, created["id"], settings.holdings_csv)
        return created


def delete_portfolio(db_path, profile_id, book):
    with transaction(db_path) as db:
        books = [r[0] for r in db.execute("SELECT id FROM paper_portfolios WHERE profile_id=? ORDER BY rowid", (profile_id,))]
        if book not in books:
            raise LookupError("Portfolio not found.")
        if book == LIVE_BOOK or len(books) == 1:
            raise ValueError("Keep the built-in portfolio and at least one portfolio per profile.")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "paper_automation_runs" in tables:
            if db.execute("SELECT 1 FROM paper_automation_runs WHERE book=? AND enabled=1", (book,)).fetchone():
                raise ValueError("Stop automation before deleting this portfolio.")
            # A stopped run can still hold broker-side exposure whose stop lives only in automation_positions.
            # A local book's simulated holdings are deleted with it, so only broker-held exposure blocks.
            linked_book = "sandbox_book" in tables and db.execute(
                "SELECT 1 FROM sandbox_book WHERE book=?", (book,)).fetchone()
            managed = db.execute(
                """SELECT COUNT(*) FROM automation_positions p JOIN paper_automation_runs r ON r.id=p.run
                   WHERE r.book=? AND p.status IN ('pending','open','exiting','error')
                     AND (p.venue='webull' OR ?)""", (book, 1 if linked_book else 0)).fetchone()[0] \
                if "automation_positions" in tables else 0
            if managed:
                raise ValueError(f"This portfolio still has {managed} automation-managed broker position(s). Let "
                                 "their exits finish, or close them, before deleting, so no position loses its stop.")
            if "scanner_log" in tables:
                db.execute("DELETE FROM scanner_log WHERE job IN (SELECT id FROM paper_automation_jobs WHERE book=?)", (book,))
            for table, key in (("scanner_runs","id"), ("run_symbols","run"), ("automation_run_settings","run"),
                               ("automation_signals","run"), ("automation_positions","run"),
                               ("strategy_selections","run"), ("automation_run_events","run")):
                if table in tables:
                    db.execute(f"DELETE FROM {table} WHERE {key} IN (SELECT id FROM paper_automation_runs WHERE book=?)", (book,))
            db.execute("DELETE FROM paper_automation_jobs WHERE book=?", (book,))
            db.execute("DELETE FROM paper_automation_runs WHERE book=?", (book,))
        if "tickets" in tables:
            if db.execute("SELECT 1 FROM tickets WHERE book=? AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')",(book,)).fetchone():
                raise ValueError("Resolve pending Webull submissions before unlinking.")
            db.execute("DELETE FROM tickets WHERE book=?",(book,))
            db.execute("DELETE FROM contracts WHERE book=?",(book,))
            db.execute("DELETE FROM sandbox_book WHERE book=?",(book,))
        if "paper_risk" in tables:
            db.execute("DELETE FROM paper_risk WHERE book=?", (book,))
        db.execute("UPDATE watchlists SET tag=NULL WHERE tag=?", (book,))
        db.execute("DELETE FROM paper_fills WHERE order_id IN (SELECT id FROM paper_orders WHERE account_id=?)", (book,))
        for table in ("paper_pnl", "paper_orders", "paper_positions"):
            db.execute(f"DELETE FROM {table} WHERE account_id=?", (book,))
        db.execute("DELETE FROM opening_positions WHERE book=?", (book,))
        db.execute("DELETE FROM portfolio_contributions WHERE portfolio_id=?", (book,))
        db.execute("DELETE FROM paper_portfolios WHERE id=?", (book,))
        db.execute("DELETE FROM paper_accounts WHERE id=?", (book,))
        return {"selected": next(key for key in books if key != book)}


def add_contribution(db_path, profile_id, book, contribution):
    from .imports import flow_time
    with transaction(db_path) as connection:
        if venues.linked(connection,book):
            raise ValueError("Webull manages sandbox funding.")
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
                           (book, request_id, str(contribution.amount), stamp(flow_time(connection, book))))
        cash = Decimal(portfolio["cash"]) + contribution.amount
        connection.execute("UPDATE paper_accounts SET cash = ? WHERE id = ?", (str(cash), book))


def update_portfolio(db_path, profile_id, book, settings):
    with transaction(db_path) as connection:
        portfolio = connection.execute(
            """UPDATE paper_portfolios SET name = ?, symbol = ?
               WHERE profile_id = ? AND id = ? RETURNING *""",
            (settings.name, settings.symbol, profile_id, book),
        ).fetchone()
        if portfolio is None:
            raise LookupError("Portfolio not found.")
        return dict(portfolio)
