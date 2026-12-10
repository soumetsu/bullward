"""Local long-only paper accounts and append-only valuation history."""

from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import sqlite3

from .candles import load_observed_minutes
from .observations import SOURCE
from .timeframes import aggregate_candles

STARTING_CASH = "1000"
LIVE_BOOK = "live"
DEFAULT_ORDER_SIZE = 1
MAX_DECISION_AGE = timedelta(minutes=5)

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS paper_accounts (
    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, cash TEXT NOT NULL,
    shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0),
    cost_basis TEXT NOT NULL DEFAULT '0', realized TEXT NOT NULL DEFAULT '0',
    cursor_id INTEGER REFERENCES observations(id)
);
CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES paper_accounts(id),
    request_id TEXT NOT NULL, symbol TEXT NOT NULL, action TEXT NOT NULL, side TEXT NOT NULL,
    requested_quantity TEXT, quantity INTEGER, submitted_at TEXT NOT NULL, after_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'rejected')), reason TEXT,
    UNIQUE (account_id, request_id)
);
CREATE TABLE IF NOT EXISTS paper_fills (
    order_id INTEGER PRIMARY KEY REFERENCES paper_orders(id),
    observation_id INTEGER NOT NULL REFERENCES observations(id),
    price TEXT NOT NULL, executed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_pnl (
    id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES paper_accounts(id),
    symbol TEXT NOT NULL, event TEXT NOT NULL, event_key TEXT NOT NULL,
    event_time TEXT NOT NULL, price_time TEXT NOT NULL, price TEXT NOT NULL,
    cash TEXT NOT NULL, shares INTEGER NOT NULL, realized TEXT NOT NULL,
    unrealized TEXT NOT NULL, total TEXT NOT NULL,
    UNIQUE(account_id, event, event_key)
);
"""


@contextmanager
def transaction(db_path):
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def stamp(time):
    return time.isoformat(timespec="microseconds")


def _has_accounts(connection):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paper_accounts'"
    ).fetchone() is not None


def has_positions(connection):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE name='paper_positions'").fetchone() is not None


def initialize_paper(db_path):
    with closing(sqlite3.connect(db_path)) as connection, connection:
        if not _has_accounts(connection):
            connection.executescript(SCHEMA)
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(paper_orders)")}
        for name, declaration in (
            ("order_type", "TEXT NOT NULL DEFAULT 'market'"),
            ("trigger_price", "TEXT"), ("cancelled_at", "TEXT"), ("checked_id", "INTEGER"),
        ):
            if name not in columns:
                connection.execute(f"ALTER TABLE paper_orders ADD COLUMN {name} {declaration}")
        if not has_positions(connection):
            connection.execute("""CREATE TABLE IF NOT EXISTS paper_positions (
                account_id TEXT REFERENCES paper_accounts(id), symbol TEXT NOT NULL,
                shares INTEGER NOT NULL CHECK(shares >= 0), cost_basis TEXT NOT NULL,
                PRIMARY KEY(account_id, symbol))""")


def _account(connection, book):
    return connection.execute("SELECT * FROM paper_accounts WHERE id = ?", (book,)).fetchone()


def position(connection, book, symbol):
    # Existing accounts retain their original position. All positions share cash and realized P&L.
    account = _account(connection, book)
    if not account or account["cursor_id"] is not None or symbol == account["symbol"]:
        return account
    row = connection.execute("SELECT shares, cost_basis FROM paper_positions WHERE account_id=? AND symbol=?",
                             (book, symbol)).fetchone() if has_positions(connection) else None
    return dict(account, symbol=symbol, shares=row[0] if row else 0, cost_basis=row[1] if row else "0")


def holdings(connection, book):
    primary = _account(connection, book)
    if primary["shares"]:
        yield primary
    if has_positions(connection):
        for row in connection.execute("SELECT symbol FROM paper_positions WHERE account_id=? AND shares>0", (book,)):
            yield position(connection, book, row[0])


def watched_symbols(db_path):
    with closing(sqlite3.connect(db_path)) as db:
        return {row[0] for row in db.execute("""
            SELECT symbol FROM paper_positions WHERE shares>0 UNION
            SELECT o.symbol FROM paper_orders o JOIN paper_accounts a ON a.id=o.account_id
            WHERE a.cursor_id IS NULL AND o.status='pending'""")}


def is_live_book(connection, book):
    if book == LIVE_BOOK:
        return True
    account = connection.execute(
        "SELECT cursor_id FROM paper_accounts WHERE id = ?", (book,),
    ).fetchone() if _has_accounts(connection) else None
    return account is not None and account[0] is None


def _observation(connection, row_id, symbol):
    return connection.execute(
        """SELECT id, source_time_ms, received_at_utc, source_message_json ->> '$.price' AS price
           FROM observations WHERE id = ? AND ticker = ?""",
        (row_id, symbol),
    ).fetchone()


def _last_trade(connection, symbol):
    if not connection.execute("SELECT 1 FROM observations WHERE source=? AND ticker=? LIMIT 1",
                              (SOURCE, symbol)).fetchone():
        return None
    row = connection.execute(
        """SELECT id FROM observations WHERE ticker=? AND source=?
           ORDER BY source_time_ms DESC, id DESC LIMIT 1""", (symbol, SOURCE)
    ).fetchone()
    return _observation(connection, row[0], symbol) if row else None


def fill_manual(connection, book, symbol, order, cursor, quote_id):
    """Use only the pinned receipt. Never convert an automation order into an instant fill."""
    if order["order_type"] != "market" or order["symbol"] != symbol:
        raise ValueError("Only a matching market order can use the displayed trade.")
    if order["status"] != "pending":
        return dict(order)
    account = position(connection, book, symbol)
    if (not account or account["symbol"] != symbol or account["cursor_id"] != cursor
            or order["account_id"] != book or _linked_job(connection, order["id"])):
        raise ValueError("Only a manual order in the current account can fill here.")
    quote = _observation(connection, cursor, symbol) if cursor else _last_trade(connection, symbol)
    if not quote or quote["id"] != quote_id or (price := _price(quote["price"])) is None:
        raise ValueError("The displayed trade changed or is unavailable. Check the price and try again.")
    _fill(connection, account, order, quote, price)
    return dict(connection.execute("SELECT * FROM paper_orders WHERE id=?", (order["id"],)).fetchone())


def fill_paused_order(db_path, book, symbol, order_id, cursor):
    with transaction(db_path) as connection:
        order = connection.execute("SELECT * FROM paper_orders WHERE id=? AND account_id=?",
                                   (order_id, book)).fetchone()
        if not order or not cursor:
            raise ValueError("Choose a pending replay order.")
        return fill_manual(connection, book, symbol, order, cursor, cursor)


def _public_order(row):
    result = dict(row)
    if result.get("cancelled_at"):
        result["status"] = "cancelled"
    return result


def cancel_manual(db_path, book, order_id):
    with transaction(db_path) as connection:
        order = connection.execute("SELECT * FROM paper_orders WHERE id=? AND account_id=?",
                                   (order_id, book)).fetchone()
        if not order or _linked_job(connection, order_id):
            raise ValueError("Choose a manual order in this portfolio.")
        if order["cancelled_at"]:
            return _public_order(order)
        if order["status"] != "pending":
            raise ValueError("This order is no longer pending.")
        # Keep the original SQLite status constraint on existing ledgers.
        connection.execute("UPDATE paper_orders SET status='rejected', reason='Cancelled by user', "
                           "cancelled_at=? WHERE id=?", (stamp(datetime.now(UTC)), order_id))
        return _public_order(connection.execute("SELECT * FROM paper_orders WHERE id=?", (order_id,)).fetchone())


def execute_action(db_path, book, symbol, action, request_id, quantity=None, cursor=None, quote_id=None,
                   order_type="market", trigger_price=None):
    """Manual orders can explicitly pin a price. Other orders wait for a later receipt."""
    if order_type == "market":
        if trigger_price is not None:
            raise ValueError("Market orders do not take a trigger price.")
    elif order_type in ("limit", "stop") and action in ("buy", "sell", "close"):
        if quote_id is not None:
            raise ValueError("Limit and stop orders require a later trade.")
        price = _price(trigger_price)
        if price is None or price > Decimal("999999999") or price.as_tuple().exponent < -6:
            raise ValueError("Enter a positive price up to 999999999 with at most six decimal places.")
        trigger_price = format(price.normalize(), "f")
    else:
        raise ValueError("Invalid order type or action.")
    if action in ("hold", "wait"):
        return None
    if action not in ("buy", "sell", "close"):
        raise ValueError("Unknown paper action.")
    initialize_paper(db_path)
    with transaction(db_path) as connection:
        order = submit_order(connection, book, symbol, action, request_id, quantity, cursor,
                             order_type=order_type, trigger_price=trigger_price)
        if quote_id is not None:
            return fill_manual(connection, book, symbol, order, cursor, quote_id)
        return order


def ensure_account(connection, book, symbol, cursor):
    if cursor is None and not is_live_book(connection, book):
        raise ValueError("Choose a paper portfolio or start replay before placing an order.")
    connection.execute(
        "INSERT OR IGNORE INTO paper_accounts (id, symbol, cash, cursor_id) VALUES (?, ?, ?, ?)",
        (book, symbol, STARTING_CASH, cursor),
    )
    account = position(connection, book, symbol)
    if symbol != account["symbol"] or cursor != account["cursor_id"]:
        raise ValueError("The order must use the current paper account and replay observation.")
    return account


def submit_order(connection, book, symbol, action, request_id, quantity, cursor, *,
                 order_type="market", trigger_price=None):
    """Record an order in the caller's SQLite transaction."""
    from .venues import linked
    if linked(connection,book):
        raise ValueError("Use the Webull paper ticket for this portfolio.")
    live = is_live_book(connection, book)
    if live and cursor is not None:
        raise ValueError("A paper portfolio cannot use a replay cursor.")
    requested = repr(quantity)
    prior = connection.execute(
        "SELECT * FROM paper_orders WHERE account_id = ? AND request_id = ?", (book, request_id)
    ).fetchone()
    if prior:
        if (symbol, action, requested, order_type, trigger_price) != (
                prior["symbol"], prior["action"], prior["requested_quantity"], prior["order_type"], prior["trigger_price"]):
            raise ValueError("That request ID belongs to a different order.")
        return _public_order(prior)

    if live:
        submitted = stamp(datetime.now(UTC))
        fence, = connection.execute("SELECT COALESCE(MAX(id), 0) FROM observations").fetchone()
    else:
        observation = _observation(connection, cursor, symbol)
        if observation is None:
            raise ValueError("Start replay before placing a paper order.")
        submitted, fence = observation["received_at_utc"], observation["id"]

    account = ensure_account(connection, book, symbol, cursor)
    if action == "close":
        quantity = account["shares"]
    side = "buy" if action == "buy" else "sell"
    reason = None
    if action == "close" and not quantity:
        reason = "There is no position to close."
    elif type(quantity) is not int or not 1 <= quantity <= 2**53 - 1:
        reason = "Enter a positive whole number of shares."
        quantity = None
    elif side == "sell" and quantity > account["shares"]:
        reason = "The account has fewer shares than requested."

    order = connection.execute(
        """INSERT INTO paper_orders
           (account_id, request_id, symbol, action, side, requested_quantity, quantity,
            submitted_at, after_id, status, reason, order_type, trigger_price)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *""",
        (book, request_id, symbol, action, side, requested, quantity,
         submitted, fence, "rejected" if reason else "pending", reason, order_type, trigger_price),
    ).fetchone()
    return dict(order)


def _price(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount > 0 else None


def _pnl(connection, account, event, key, event_time, price_time, price):
    realized = Decimal(account["realized"])
    unrealized = account["shares"] * price - Decimal(account["cost_basis"])
    for other in holdings(connection, account["id"]):
        if other["symbol"] == account["symbol"]:
            continue
        mark = connection.execute("SELECT price FROM paper_pnl WHERE account_id=? AND symbol=? ORDER BY id DESC LIMIT 1",
                                  (account["id"], other["symbol"])).fetchone()
        if mark:
            unrealized += other["shares"] * Decimal(mark[0]) - Decimal(other["cost_basis"])
    connection.execute(
        """INSERT INTO paper_pnl (account_id, symbol, event, event_key, event_time, price_time,
           price, cash, shares, realized, unrealized, total) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(account_id, event, event_key) DO NOTHING""",
        (account["id"], account["symbol"], event, str(key), event_time, price_time, str(price),
         account["cash"], account["shares"], str(realized), str(unrealized), str(realized + unrealized)),
    )


def _mark_candles(connection, account, candles):
    if not account["shares"]:
        return
    last = connection.execute(
        "SELECT event_time FROM paper_pnl WHERE account_id = ? AND symbol = ? ORDER BY id DESC LIMIT 1", (account["id"], account["symbol"])
    ).fetchone()
    for row in candles:
        candle = row["candle"]
        ended_at = stamp(datetime.fromisoformat(candle["timestamp"]) + timedelta(minutes=1))
        if row["ended"] and (not last or ended_at > last["event_time"]):
            price = _price(candle["close"])
            if price is not None:
                _pnl(connection, account, "Candle close", account["symbol"] + "/" + candle["timestamp"],
                     ended_at, ended_at, price)


def has_automation(connection):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paper_automation_jobs'"
    ).fetchone() is not None


def _linked_job(connection, order_id):
    if has_automation(connection):
        return connection.execute(
            """SELECT j.*, r.enabled FROM paper_automation_jobs j
               JOIN paper_automation_runs r ON r.id = j.run_id WHERE j.order_id = ?""", (order_id,),
        ).fetchone()
    return None


def trade_balances(account, side, quantity, price, *, close=False):
    """Apply the same exact, average-cost accounting to a ledger fill or isolated backtest."""
    cash = Decimal(account["cash"])
    basis = Decimal(account["cost_basis"])
    realized = Decimal(account["realized"])
    shares = account["shares"]
    value = quantity * price
    if side == "buy":
        if cash < value:
            raise ValueError("Insufficient cash at the observed price.")
        cash -= value
        shares += quantity
        basis += value
    elif side == "sell":
        if shares < quantity or (close and shares != quantity):
            raise ValueError("The position changed before the order could fill.")
        disposed_cost = basis if shares == quantity else basis * quantity / shares
        cash += value
        realized += value - disposed_cost
        shares -= quantity
        basis -= disposed_cost
    else:
        raise ValueError("Unknown trade side.")
    return {"cash": str(cash), "shares": shares, "cost_basis": str(basis), "realized": str(realized)}


def _matches(order, price):
    if order["order_type"] == "market":
        return True
    target = Decimal(order["trigger_price"])
    at_or_below = (order["side"] == "buy") == (order["order_type"] == "limit")
    return price <= target if at_or_below else price >= target


def _fill(connection, account, order, observation, price):
    job = _linked_job(connection, order["id"])
    if job:
        if job["status"] != "pending":
            return
        cutoff = datetime.fromisoformat(job["cutoff"])
        market_time = datetime.fromtimestamp(observation["source_time_ms"] / 1000, UTC)
        clock = (datetime.now(UTC) if account["cursor_id"] is None
                 else datetime.fromisoformat(observation["received_at_utc"]))
        reason = None
        if not job["enabled"]:
            reason = "Paper automation stopped before the fill."
        elif clock - cutoff > MAX_DECISION_AGE:
            reason = "The decision expired before the fill."
        elif market_time < cutoff:
            reason = "The next receipt carried a market price from before the decision cutoff."
        if reason:
            _reject_fill(connection, order["id"], job, reason)
            return
    order_id = order["id"]
    try:
        balances = trade_balances(account, order["side"], order["quantity"], price, close=order["action"] == "close")
    except ValueError as error:
        _reject_fill(connection, order_id, job, str(error))
        return
    executed_at = observation["received_at_utc"] if account["cursor_id"] is not None else stamp(datetime.now(UTC))
    connection.execute(
        "INSERT INTO paper_fills VALUES (?, ?, ?, ?)", (order_id, observation["id"], str(price), executed_at)
    )
    connection.execute("UPDATE paper_orders SET status = 'filled' WHERE id = ?", (order_id,))
    book = account["id"]
    connection.execute("UPDATE paper_accounts SET cash=?, realized=? WHERE id=?",
                       (balances["cash"], balances["realized"], book))
    if _account(connection, book)["symbol"] == account["symbol"]:
        connection.execute("UPDATE paper_accounts SET shares=?, cost_basis=? WHERE id=?",
                           (balances["shares"], balances["cost_basis"], book))
    else:
        connection.execute("INSERT OR REPLACE INTO paper_positions VALUES (?, ?, ?, ?)",
                           (book, account["symbol"], balances["shares"], balances["cost_basis"]))
    price_time = stamp(datetime.fromtimestamp(observation["source_time_ms"] / 1000, UTC))
    _pnl(connection, position(connection, book, account["symbol"]), "Fill", order_id,
         executed_at, price_time, price)
    if job:
        connection.execute("UPDATE paper_automation_jobs SET status = 'filled' WHERE id = ?", (job["id"],))


def _reject_fill(connection, order_id, job, reason):
    connection.execute("UPDATE paper_orders SET status = 'rejected', reason = ? WHERE id = ?", (reason, order_id))
    if job:
        connection.execute(
            "UPDATE paper_automation_jobs SET status = 'skipped', reason = ? WHERE id = ?", (reason, job["id"]),
        )


def replay_account_cursor(db_path, book, symbol):
    """Recover a committed step after navigation and protect next-receipt fills."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if not _has_accounts(connection):
            return None, False
        row = connection.execute(
            """SELECT cursor_id, EXISTS (
                   SELECT 1 FROM paper_orders WHERE account_id = a.id AND status = 'pending'
               ) FROM paper_accounts a WHERE id = ? AND symbol = ? AND cursor_id IS NOT NULL""",
            (book, symbol),
        ).fetchone()
        return row or (None, False)


def advance_replay_account(db_path, book, symbol, previous_id, observation_id, candles, *, skipping=False):
    with transaction(db_path) as connection:
        if not _has_accounts(connection):
            raise ValueError("Place a paper order before advancing this account.")
        account = _account(connection, book)
        if account is None or account["symbol"] != symbol or account["cursor_id"] is None:
            raise ValueError("No paper account for this replay.")
        if account["cursor_id"] == observation_id:
            return
        if account["cursor_id"] != previous_id:
            raise ValueError("The paper account is at a different replay observation.")
        observation = _observation(connection, observation_id, symbol)
        if observation is None:
            raise ValueError("Replay observation is no longer available.")
        previous = connection.execute("SELECT source, received_at_utc FROM observations WHERE id = ?", (previous_id,)).fetchone()
        current = connection.execute("SELECT source, received_at_utc FROM observations WHERE id = ?", (observation_id,)).fetchone()
        if previous[0] != current[0] or (current[1], observation_id) <= (previous[1], previous_id):
            raise ValueError("Replay must move forward in the same recording.")
        _mark_candles(connection, account, candles)
        price = _price(observation["price"])
        if price is not None:
            orders = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND status = 'pending' ORDER BY id", (book,)
            ).fetchall()
            if skipping and orders:
                raise ValueError("A new order needs the next receipt. Resume replay to process it.")
            for order in orders:
                if _matches(order, price):
                    _fill(connection, _account(connection, book), order, observation, price)
        connection.execute("UPDATE paper_accounts SET cursor_id = ? WHERE id = ?", (observation_id, book))


def _live_fills(connection, book):
    orders = connection.execute(
        "SELECT * FROM paper_orders WHERE account_id = ? AND status = 'pending' ORDER BY id", (book,)
    ).fetchall()
    matches = []
    for order in orders:
        rows = connection.execute(
            """SELECT id, source_time_ms, received_at_utc, source_message_json ->> '$.price' AS price,
                      source_message_json ->> '$.kind' AS kind
               FROM observations WHERE source = ? AND ticker = ? AND id > ? AND received_at_utc > ?
               ORDER BY received_at_utc, id""",
            (SOURCE, order["symbol"], order["checked_id"] or order["after_id"], order["submitted_at"]),
        )
        checked = 0
        for row in rows:
            checked = max(checked, row["id"])
            # The first snapshot after startup can still describe a much older trade.
            if (row["kind"] == "stock_snapshot" and
                    datetime.fromtimestamp(row["source_time_ms"] / 1000, UTC) < datetime.fromisoformat(order["submitted_at"])):
                continue
            if (price := _price(row["price"])) is not None and _matches(order, price):
                matches.append((row["received_at_utc"], row["id"], order["id"], order, row, price))
                break
        else:
            if checked:
                connection.execute("UPDATE paper_orders SET checked_id=? WHERE id=?", (checked, order["id"]))
    return sorted(matches)


def _live_candles(db_path, symbol, cutoff, at_id=None):
    options = {"as_of": cutoff}
    if at_id is not None:
        options["at_id"] = at_id
    minutes, _ = load_observed_minutes(db_path, symbol, **options)
    return aggregate_candles(minutes, "1m", cutoff)


def process_live_account(db_path):
    """Catch up pending orders after a restart and mark completed one-minute candles."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        if not _has_accounts(reader):
            return
        extra = "OR EXISTS (SELECT 1 FROM paper_positions WHERE account_id=a.id AND shares>0)" if has_positions(reader) else ""
        books = reader.execute(
            f"""SELECT id FROM paper_accounts AS a WHERE cursor_id IS NULL AND
               (shares > 0 {extra} OR EXISTS (SELECT 1 FROM paper_orders WHERE account_id = a.id AND status = 'pending'))"""
        ).fetchall()
        if not books:
            return
    with transaction(db_path) as connection:
        latest_candles = {}
        cutoff = datetime.now(UTC)
        for (book,) in books:
            for receipt, row_id, _, order, observation, price in _live_fills(connection, book):
                account = position(connection, book, order["symbol"])
                if account["shares"]:
                    candles = _live_candles(db_path, account["symbol"], datetime.fromisoformat(receipt), row_id)
                    _mark_candles(connection, account, candles)
                _fill(connection, account, order, observation, price)
            for account in holdings(connection, book):
                symbol = account["symbol"]
                if symbol not in latest_candles:
                    latest_candles[symbol] = _live_candles(db_path, symbol, cutoff)
                _mark_candles(connection, account, latest_candles[symbol])


def paper_state(db_path, book, symbol):
    account = {"id": book, "symbol": symbol, "cash": STARTING_CASH, "shares": 0}
    orders, pnl, books = [], [], []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        if _has_accounts(connection):
            stored = position(connection, book, symbol)
            if stored:
                account = dict(stored)
                orders = [_public_order(row) for row in connection.execute(
                    """SELECT o.*, f.price, f.observation_id, f.executed_at, m.source_time_ms
                       FROM paper_orders o LEFT JOIN paper_fills f ON f.order_id = o.id
                       LEFT JOIN observations m ON m.id = f.observation_id
                       WHERE o.account_id = ? ORDER BY o.id DESC""", (book,),
                )]
                pnl = [dict(row) for row in connection.execute(
                    "SELECT * FROM paper_pnl WHERE account_id = ? ORDER BY id DESC", (book,),
                )]
            books = [dict(row) for row in connection.execute(
                """SELECT a.id, a.symbol, MIN(o.submitted_at) AS first_order
                   FROM paper_accounts a JOIN paper_orders o ON a.id = o.account_id
                   WHERE a.cursor_id IS NOT NULL GROUP BY a.id ORDER BY MIN(o.id) DESC"""
            )]
        quote = _last_trade(connection, symbol) if is_live_book(connection, book) else None
        automated = {}
        if has_automation(connection):
            grouped = connection.execute("SELECT 1 FROM sqlite_master WHERE name='run_symbols'").fetchone()
            mode = "s.mode" if grouped else "'openai'"
            join = "LEFT JOIN run_symbols s ON s.run=j.run_id AND s.ticker=j.symbol" if grouped else ""
            automated = dict(connection.execute(
                f"SELECT j.order_id,{mode} FROM paper_automation_jobs j {join} WHERE j.book=? AND j.order_id IS NOT NULL", (book,)))
        for order in orders:
            mode = automated.get(order["id"], "manual")
            order["origin"] = {"manual": "Manual", "openai": "OpenAI", None: "OpenAI"}.get(mode) or mode.upper()
            if order["status"] == "pending":
                order["manual"] = order["id"] not in automated
    return {"account": account, "orders": orders, "pnl": pnl, "replays": books,
            "last_trade": dict(quote) if quote and _price(quote["price"]) else None}
