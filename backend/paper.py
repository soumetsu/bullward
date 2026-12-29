"""Local long-only paper accounts and append-only valuation history."""

from contextlib import closing, contextmanager
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby
import sqlite3

from . import costs, order_hours
from .bar_reads import last_trade as _last_trade, observation as _observation
from .candles import load_observed_minutes
from .database import BUSY_TIMEOUT_MS, migrate_database
from .observations import SOURCE
from .timeframes import EASTERN, aggregate_candles, trading_bounds

STARTING_CASH = "1000"
LIVE_BOOK = "live"
DEFAULT_ORDER_SIZE = 1
MAX_DECISION_AGE = timedelta(minutes=5)

@contextmanager
def transaction(db_path):
    with closing(sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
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
    migrate_database(db_path)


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


def imported_mark(connection, book, symbol):
    """(price, applied_at, last_order) of the latest CSV import that changed this holding, or None (Prompt 87 B-be)."""
    return connection.execute("""SELECT price, applied_at, last_order FROM portfolio_adjustments
                                 WHERE book=? AND symbol=? ORDER BY applied_at DESC, id DESC LIMIT 1""",
                              (book, symbol)).fetchone()


def imported_value(connection, book, symbol, shares, price, last_order, before="9999"):
    """Value of a holding that no market print has priced since its CSV import. Shares filled afterwards (a manual order
    pinned to the older displayed trade) enter at their fill price and leave at the holding's average value, so buying
    is neither a gain nor a loss. The import price only covers what is left of the imported shares. ``before`` values
    the ``shares`` held at an earlier time."""
    filled = connection.execute("SELECT ref FROM scanner_last_fill WHERE book=? AND code=? AND instrument='stock'",
                                (book, symbol)).fetchone()
    # After an import read only the newest orders of all books; a holding imported at creation reads its own book's.
    # They replay in the order they were recorded (paper_pnl.id): the clock can step back, and an older limit order can
    # fill after a newer one.
    fills = connection.execute(f"""SELECT o.side, o.quantity, f.price FROM paper_orders o
        JOIN paper_fills f ON f.order_id=o.id
        JOIN paper_pnl p ON p.account_id=o.account_id AND p.event='Fill' AND p.event_key=CAST(o.id AS TEXT)
        WHERE o.id>? AND {"+" if last_order else ""}o.account_id=? AND o.symbol=? AND f.executed_at<?
        ORDER BY +p.id""", (last_order, book, symbol, before)).fetchall() \
        if filled and int(filled[0]) > last_order else []
    held = shares - sum(quantity if side == "buy" else -quantity for side, quantity, _ in fills)
    value = held * Decimal(price)
    for side, quantity, paid in fills:
        value += quantity * Decimal(paid) if side == "buy" else -(value * quantity / held if held else 0)
        held += quantity if side == "buy" else -quantity
    return value


def _marked_until(connection, book, symbol):
    """When this holding was last valued: its latest P&L event or CSV import. Earlier candles are never marked."""
    last = connection.execute(
        "SELECT event_time FROM paper_pnl WHERE account_id = ? AND symbol = ? ORDER BY id DESC LIMIT 1", (book, symbol)
    ).fetchone()
    imported = imported_mark(connection, book, symbol)
    return max((row for row in (last and last[0], imported and imported[1]) if row), default=None)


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


NOT_IN_SESSION = ("Market orders fill in regular hours only, at a trade of the same session. Send the order for the next "
                  "eligible trade, or use a limit order with extended hours.")


def _in_session(trade):
    return order_hours.session_trade(datetime.fromtimestamp(trade["source_time_ms"] / 1000, UTC), datetime.now(UTC))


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
    if cursor is None and not _in_session(quote):
        raise ValueError(NOT_IN_SESSION)
    _fill(connection, account, order, quote, price, pinned=True)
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


def _exit_engine_order(connection, book, order_id):
    """Whether the exit engine sent this order for a position it manages. Those orders have no automation job."""
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='automation_positions'").fetchone()
                and connection.execute("SELECT 1 FROM automation_positions WHERE book=? AND (exit_order=? OR entry_order=?) LIMIT 1",
                                       (book, order_id, order_id)).fetchone())


def _own_order(connection, book, order_id):
    """A manual order of this portfolio, whatever its status."""
    order = connection.execute("SELECT * FROM paper_orders WHERE id=? AND account_id=?", (order_id, book)).fetchone()
    if not order:
        raise ValueError("Choose a manual order in this portfolio.")
    if _linked_job(connection, order_id) or _exit_engine_order(connection, book, order_id):
        raise ValueError("Automation manages this order. Choose a manual order in this portfolio.")
    return order


ORDER_CHANGED = "This order changed since you reviewed it. Review it again."


def _check_expected(order, expected):
    """Refuse a change made from a stale view: ``expected`` is the order as the user confirmed it (Prompt 95 review)."""
    if not expected:
        return
    def same_price(a, b):
        return (a is None and b is None) or (a is not None and b is not None and _price(a) == _price(b))
    if (int(expected.get("quantity") or 0) != (order["quantity"] or 0)
            or expected.get("order_type") != order["order_type"]
            or not same_price(expected.get("trigger_price"), order["trigger_price"])
            or (expected.get("hours") or None) != (order["hours"] or None)):
        raise ValueError(ORDER_CHANGED)


def cancel_manual(db_path, book, order_id, expected=None):
    with transaction(db_path) as connection:
        order = _own_order(connection, book, order_id)
        if order["cancelled_at"]:
            return _public_order(order)
        if order["status"] != "pending":
            raise ValueError("This order is no longer pending.")
        _check_expected(order, expected)
        # Keep the original SQLite status constraint on existing ledgers.
        connection.execute("UPDATE paper_orders SET status='rejected', reason='Cancelled by user', "
                           "cancelled_at=? WHERE id=?", (stamp(datetime.now(UTC)), order_id))
        return _public_order(connection.execute("SELECT * FROM paper_orders WHERE id=?", (order_id,)).fetchone())


def modify_manual(db_path, book, order_id, *, quantity=None, order_type=None, trigger_price=None, hours=None, expected=None):
    """Change a pending manual order in place. None keeps a value. A changed live order counts as sent now, so only a later
    trade fills it: at its new price an earlier trade could otherwise do so. ``requested_quantity`` stays as it was sent,
    so a repeated submission is never a second order."""
    from .venues import linked
    if (quantity, order_type, trigger_price, hours) == (None,) * 4:
        raise ValueError("Choose what to change.")
    with transaction(db_path) as connection:
        if linked(connection, book):
            raise ValueError("Use the Webull paper modify route for this portfolio.")
        order = _own_order(connection, book, order_id)
        if order["status"] != "pending" or order["cancelled_at"]:
            raise ValueError("This order is no longer pending.")
        _check_expected(order, expected)
        live = is_live_book(connection, book)

        size = order["quantity"] if quantity is None else _whole_shares(quantity)
        if order["side"] == "sell" and size != order["quantity"]:
            _check_sellable(connection, order, size)

        kind = order["order_type"] if order_type is None else order_type
        if kind not in ("market", "limit", "stop"):
            raise ValueError("Choose a market, limit or stop order.")
        changed = kind != order["order_type"]
        if kind == "market":
            if trigger_price is not None:
                raise ValueError("Market orders do not take a trigger price.")
            trigger = None
        elif trigger_price is not None:
            trigger = _trigger_price(trigger_price)
        elif changed:
            raise ValueError(f"Enter a {kind} price.")      # the old price meant something else
        else:
            trigger = order["trigger_price"]

        session = hours if hours is not None else None if kind == "market" else order["hours"]
        if session is None and changed and kind != "market" and live:
            session = order_hours.REGULAR       # without hours a limit order would fill at any time, like automation's own
        order_hours.check(session, kind, replay=not live)

        # An order that closes the position sells exactly what is held, so with another size it is a plain sale.
        action = "sell" if order["action"] == "close" and size != order["quantity"] else order["action"]
        if (size, kind, trigger, session) == tuple(order[name] for name in ("quantity", "order_type", "trigger_price", "hours")):
            return _public_order(order)
        submitted, reason = (stamp(datetime.now(UTC)), CHANGED) if live else (order["submitted_at"], order["reason"])
        return _public_order(connection.execute(
            """UPDATE paper_orders SET quantity=?, order_type=?, trigger_price=?, hours=?, action=?, submitted_at=?,
               reason=? WHERE id=? RETURNING *""", (size, kind, trigger, session, action, submitted, reason, order_id)).fetchone())


MAX_ORDER_SHARES = 1_000_000
CHANGED = "Changed by user"     # the reason of a changed live order; _live_fills reads it


def _whole_shares(value):
    amount = None if isinstance(value, bool) else _price(value)
    if amount is None or amount > MAX_ORDER_SHARES or amount % 1:
        raise ValueError(f"Enter a whole number of shares from 1 to {MAX_ORDER_SHARES}.")
    return int(amount)


def _check_sellable(connection, order, quantity):
    held = position(connection, order["account_id"], order["symbol"])["shares"]
    others, = connection.execute("""SELECT COALESCE(SUM(quantity), 0) FROM paper_orders WHERE account_id=?
                                    AND status='pending' AND symbol=? AND side='sell' AND id<>?""",
                                 (order["account_id"], order["symbol"], order["id"])).fetchone()
    if quantity > held:
        raise ValueError("The account has fewer shares than requested.")
    if quantity > order["quantity"] and quantity + others > held:      # a smaller sale never adds to what is promised
        raise ValueError(f"Other open sell orders already cover {others} of the {held} shares.")


def _trigger_price(value):
    price = _price(value)
    if price is None or price > Decimal("999999999") or price.as_tuple().exponent < -6:
        raise ValueError("Enter a positive price up to 999999999 with at most six decimal places.")
    return format(price.normalize(), "f")


def execute_action(db_path, book, symbol, action, request_id, quantity=None, cursor=None, quote_id=None,
                   order_type="market", trigger_price=None, hours=None, keep_automation=False):
    """Manual orders can explicitly pin a price. Other orders wait for a later receipt."""
    if order_type == "market":
        if trigger_price is not None:
            raise ValueError("Market orders do not take a trigger price.")
    elif order_type in ("limit", "stop") and action in ("buy", "sell", "close"):
        if quote_id is not None:
            raise ValueError("Limit and stop orders require a later trade.")
        trigger_price = _trigger_price(trigger_price)
    else:
        raise ValueError("Invalid order type or action.")
    order_hours.check(hours, order_type, replay=cursor is not None)
    if action in ("hold", "wait"):
        return None
    if action not in ("buy", "sell", "close"):
        raise ValueError("Unknown paper action.")
    with transaction(db_path) as connection:
        order = submit_order(connection, book, symbol, action, request_id, quantity, cursor,
                             order_type=order_type, trigger_price=trigger_price, hours=hours,
                             keep_automation=keep_automation)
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


# Shares automation positions of one ticker still hold in a book. The status list is the partial index's own
# (automation_positions_book_symbol_exposure), so the read never walks the book's position history, even inside a
# fill's write transaction. A pending position counts once its entry has filled; an exit that has filled but is not
# settled yet no longer counts (settlement then lowers the quantity or closes the position and clears exit_order).
MANAGED_SHARES = """SELECT COALESCE(SUM(MAX(p.quantity - COALESCE((SELECT x.quantity FROM paper_orders x
                        WHERE x.id=p.exit_order AND x.status='filled'), 0), 0)), 0)
                    FROM automation_positions p WHERE p.book=? AND p.symbol=? AND p.instrument='stock'
                    AND p.status IN ('pending','open','exiting','error','unresolved_exit')
                    AND (p.status<>'pending' OR EXISTS (SELECT 1 FROM paper_orders o
                        WHERE o.id=p.entry_order AND o.status='filled'))"""


def managed_shares(connection, book, symbol):
    """Shares of ``symbol`` in ``book`` that automation positions hold (any run, stopped ones included, since the exit
    engine still manages them). See MANAGED_SHARES."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='automation_positions'").fetchone():
        return 0
    held, = connection.execute(MANAGED_SHARES, (book, symbol)).fetchone()
    return int(held or 0)


def working_manual_sells(connection, book, symbol):
    """Shares that pending manual sell orders of ``symbol`` in ``book`` will sell (not automation or exit-engine orders).
    One query on the small pending-order index (scanner_pending_orders) and the active-position index."""
    automation = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='automation_positions'").fetchone()
    owned = ("""AND NOT EXISTS (SELECT 1 FROM paper_automation_jobs j WHERE j.order_id=o.id)
                AND NOT EXISTS (SELECT 1 FROM automation_positions p WHERE p.book=o.account_id AND p.symbol=o.symbol
                    AND p.status IN ('pending','open','exiting','error','unresolved_exit')
                    AND (p.exit_order=o.id OR p.entry_order=o.id))""" if automation else "")
    total, = connection.execute(f"""SELECT COALESCE(SUM(o.quantity), 0) FROM paper_orders o
                                    WHERE o.account_id=? AND o.symbol=? AND o.status='pending' AND o.side='sell' {owned}""",
                                (book, symbol)).fetchone()
    return int(total or 0)


def ownership(connection, book, symbol, shares):
    """Whose shares these are, for the chart's Close: the user's own are the shares held minus those automation manages
    minus those working manual sells already cover. Close never sells more, so whichever order fills first, the Close
    and every earlier sell together stay within the user's own shares (Prompt 95 review)."""
    managed = managed_shares(connection, book, symbol)
    working = working_manual_sells(connection, book, symbol)
    return {"symbol": symbol, "shares": shares, "managed": managed, "working_sells": working,
            "own": max(shares - managed - working, 0)}


def submit_order(connection, book, symbol, action, request_id, quantity, cursor, *,
                 order_type="market", trigger_price=None, hours=None, keep_automation=False):
    """Record an order in the caller's SQLite transaction. order_hours.may_fill says when it fills."""
    from .venues import linked
    if linked(connection,book):
        raise ValueError("Use the Webull paper ticket for this portfolio.")
    live = is_live_book(connection, book)
    if live and cursor is not None:
        raise ValueError("A paper portfolio cannot use a replay cursor.")
    if keep_automation and action == "buy":
        raise ValueError("Only a sale can keep the shares automation manages.")
    requested = repr(quantity)
    prior = connection.execute(
        "SELECT * FROM paper_orders WHERE account_id = ? AND request_id = ?", (book, request_id)
    ).fetchone()
    if prior:
        if (symbol, action, requested, order_type, trigger_price, hours, bool(keep_automation)) != (
                prior["symbol"], prior["action"], prior["requested_quantity"], prior["order_type"], prior["trigger_price"],
                prior["hours"], bool(prior["keep_automation"])):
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
    elif side == "sell" and keep_automation and quantity > (owned := ownership(connection, book, symbol, account["shares"]))["own"]:
        # The chart's Close sells only the user's own shares (Prompt 95 review): never shares automation manages, and
        # never shares a working manual sell already covers.
        reason = (f"Automation manages {owned['managed']} of these shares"
                  + (f" and working sell orders cover {owned['working_sells']}" if owned["working_sells"] else "")
                  + f"; this sale may sell at most {owned['own']}.")

    order = connection.execute(
        """INSERT INTO paper_orders
           (account_id, request_id, symbol, action, side, requested_quantity, quantity,
            submitted_at, after_id, status, reason, order_type, trigger_price, hours, keep_automation)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *""",
        (book, request_id, symbol, action, side, requested, quantity,
         submitted, fence, "rejected" if reason else "pending", reason, order_type, trigger_price, hours,
         1 if keep_automation and side == "sell" else 0),
    ).fetchone()
    return dict(order)


def _price(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount > 0 else None


def option_sale(connection, book, code, ref, *, gain, price, held, basis, at):
    """Add a local option sale's exact gain to the account's realized total, with its own P&L row so the next stock
    fill reports only its own gain. ``basis`` is the cost of the ``held`` contracts that remain."""
    account = dict(_account(connection, book), symbol=code, shares=held, cost_basis=str(basis))
    account["realized"] = str(Decimal(account["realized"]) + gain)
    connection.execute("UPDATE paper_accounts SET realized=? WHERE id=?", (account["realized"], book))
    _pnl(connection, account, OPTION_FILL, ref, at, at, price, multiplier=100)


def option_sale_gain(connection, book, ref):
    """The realized gain one local option sale recorded, or None for a sale without a P&L row."""
    row = connection.execute("SELECT id, realized FROM paper_pnl WHERE account_id=? AND event=? AND event_key=?",
                             (book, OPTION_FILL, ref)).fetchone()
    if not row:
        return None
    before = connection.execute("SELECT realized FROM paper_pnl WHERE account_id=? AND id<? ORDER BY id DESC LIMIT 1",
                                (book, row["id"])).fetchone()
    return str(Decimal(row["realized"]) - Decimal(before[0] if before else 0))


OPTION_FILL = "Option fill"


def _pnl(connection, account, event, key, event_time, price_time, price, multiplier=1):
    realized = Decimal(account["realized"])
    unrealized = account["shares"] * price * multiplier - Decimal(account["cost_basis"])
    for other in holdings(connection, account["id"]):
        if other["symbol"] == account["symbol"]:
            continue
        mark = connection.execute("""SELECT price, event_time, event, event_key FROM paper_pnl
                                     WHERE account_id=? AND symbol=? ORDER BY id DESC LIMIT 1""",
                                  (account["id"], other["symbol"])).fetchone()
        imported = imported_mark(connection, account["id"], other["symbol"])
        # A fill is older than the import when its order is; only a candle has nothing but its time to compare.
        if imported and (not mark or (int(mark[3]) <= imported[2] if mark[2] == "Fill" else imported[1] > mark[1])):
            mark = imported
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
    last = _marked_until(connection, account["id"], account["symbol"])
    for row in candles:
        candle = row["candle"]
        ended_at = stamp(datetime.fromisoformat(candle["timestamp"]) + timedelta(minutes=1))
        if row["ended"] and (not last or ended_at > last):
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
            """SELECT j.*, r.enabled, r.paused_at FROM paper_automation_jobs j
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


def _with_friction(order, price):
    """The modeled fill for a live local order: buys pay and sells give up the half-spread and slippage the backtest
    charges (costs.fill_friction). Limit orders fill at the observed price, which already met their limit."""
    if order["order_type"] == "limit":
        return price
    friction = Decimal(str(round(costs.fill_friction(order["symbol"], float(price)), 6)))
    return max(price + friction if order["side"] == "buy" else price - friction, Decimal("0.0001"))


def _fillable_from(order, account, cutoff, traded):
    """When this decision could first fill. A sale that was still good at the close, or was decided after it, waits for the
    next open, so the night does not make it too old: dropping it would leave the position without its exit. An entry does
    expire, and so does a sale that found no trade for longer than that during the day."""
    decided = trading_bounds(cutoff)
    if (order["side"] != "sell" or account["cursor_id"] is not None
            or decided and decided[0] <= cutoff < decided[1] - MAX_DECISION_AGE):
        return cutoff
    opened = trading_bounds(traded)
    return max(cutoff, opened[0]) if opened else cutoff


def _fill(connection, account, order, observation, price, *, pinned=False):
    # Replay keeps its documented fill rules, and a manual order pinned to the displayed trade fills at that trade.
    if account["cursor_id"] is None and not pinned:
        price = _with_friction(order, price)        # before the refusals: the cap applies to the price really paid
    if order["side"] == "sell" and "keep_automation" in order.keys() and order["keep_automation"]:
        # A chart Close (Prompt 95 review): checked again here, in the fill's transaction, because an earlier sell may
        # have filled first. It never sells shares an automation position manages.
        managed = managed_shares(connection, account["id"], order["symbol"])
        if order["quantity"] > account["shares"] - managed:
            _reject_fill(connection, order["id"], None,
                         f"Automation manages {managed} of the {account['shares']} shares now held, so this Close of "
                         f"{order['quantity']} was not filled and the run keeps its shares.")
            return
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
        elif job["paused_at"] and order["side"] == "buy":
            reason = "Paper automation paused before the entry fill."
        elif clock - _fillable_from(order, account, cutoff, market_time) > MAX_DECISION_AGE:
            reason = "The decision expired before the fill."
        elif market_time < cutoff:
            reason = "The next receipt carried a market price from before the decision cutoff."
        from . import scanner_exit
        target = scanner_exit.target_for_job(connection, job["id"])
        if target is not None:
            owned = scanner_exit.owned(connection, job, "stock", order["symbol"], target=target, order_id=order["id"])
            if owned is None or owned["quantity"] != order["quantity"] or order["side"] != "sell":
                reason = reason or "Scanner exit ownership changed before the fill."
        if reason is None and order["side"] == "buy" and account["cursor_id"] is None:
            from . import paper_automation as pa
            from . import standing

            # The ticker's frozen policy: an Auto-Horizon run's own settings carry no exit profile and no cutoff.
            cfg = pa._entry_cfg(pa._settings(connection, job["run_id"]),
                                (pa._snapshot(connection, job["snapshot_id"]) or {}).get("facts"), connection=connection,
                                run_id=job["run_id"], symbol=job["symbol"], interval=job["interval"])
            reason = (standing.entry_refusal(connection, account["id"], clock, job=job)
                      or pa._entry_time_refusal(cfg, clock)
                      or pa._position_size_refusal(connection, account["id"], price, order["quantity"])
                      or pa.high_risk_fill_refusal(connection, account["id"], order, job, observation, clock, price))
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


# The subquery keeps SQLite on the small index of pending orders (scanner_pending_orders). A plain WHERE walks all of
# the account's orders, because their index is already in id order.
PENDING_ORDERS = """SELECT * FROM paper_orders WHERE id IN (
                        SELECT id FROM paper_orders WHERE account_id = ? AND status = 'pending') ORDER BY id"""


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
                PENDING_ORDERS, (book,)
            ).fetchall()
            if skipping and orders:
                raise ValueError("A new order needs the next receipt. Resume replay to process it.")
            for order in orders:
                if _matches(order, price):
                    _fill(connection, _account(connection, book), order, observation, price)
        connection.execute("UPDATE paper_accounts SET cursor_id = ? WHERE id = ?", (observation_id, book))


def _live_fills(connection, book):
    orders = connection.execute(
        PENDING_ORDERS, (book,)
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
        checked, submitted, hours = 0, datetime.fromisoformat(order["submitted_at"]), order["hours"]
        for row in rows:
            checked = max(checked, row["id"])
            traded = datetime.fromtimestamp(row["source_time_ms"] / 1000, UTC)
            # The first snapshot after startup can still describe a much older trade. An order with trading hours fills
            # only on a trade made after it, inside those hours: at night the feed repeats the last trade of the evening.
            # A changed order takes no trade of any kind from before its change, however late it arrives.
            if traded < submitted and (row["kind"] == "stock_snapshot" or order["reason"] == CHANGED):
                continue
            if (price := _price(row["price"])) is not None and _matches(order, price) and order_hours.may_fill(
                    order["order_type"], hours, traded, submitted):
                matches.append((row["received_at_utc"], row["id"], order["id"], order, row, price))
                break
        else:
            if checked:
                connection.execute("UPDATE paper_orders SET checked_id=? WHERE id=?", (checked, order["id"]))
    return sorted(matches)


def _live_candles(db_path, symbol, cutoff, at_id=None, since=None):
    """One-minute candles from the prints received by ``cutoff`` (and up to observation ``at_id``).

    ``since`` (aware datetime) bounds the read to minutes starting at or after it: one indexed range read on
    observations(ticker, source_time_ms, id) instead of the symbol's whole history. Rows, revision rule and OHLC are
    exactly those of candles.load_observed_minutes for those minutes (a revision is honoured even when it falls
    outside the window); only ``volume`` is left None, since the session-volume delta needs the previous minute and
    no caller of the bounded form reads it."""
    if since is None:
        options = {"as_of": cutoff}
        if at_id is not None:
            options["at_id"] = at_id
        minutes, _ = load_observed_minutes(db_path, symbol, **options)
        return aggregate_candles(minutes, "1m", cutoff)
    cutoff = cutoff.astimezone(UTC)
    ticker = symbol.strip().upper()
    cutoff_iso, cutoff_ms = cutoff.isoformat(timespec="microseconds"), int(cutoff.timestamp() * 1000)
    at_id = 9_223_372_036_854_775_807 if at_id is None else at_id
    since_ms = int(since.astimezone(UTC).replace(second=0, microsecond=0).timestamp() * 1000)
    minutes = []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        rows = reader.execute(
            """SELECT o.source_time_ms, o.source_message_json ->> '$.price' FROM observations AS o
               WHERE o.ticker = ? AND o.source_time_ms >= ? AND o.source_time_ms <= ? AND o.source = ?
                 AND (o.received_at_utc, o.id) <= (?, ?)
                 AND NOT EXISTS (
                     SELECT 1 FROM observations AS r
                     WHERE o.source_event_id IS NOT NULL AND r.source = o.source AND r.ticker = o.ticker
                       AND r.source_event_id = o.source_event_id AND r.revision_of_id = o.id
                       AND (r.received_at_utc, r.id) <= (?, ?) AND r.source_time_ms <= ?)
               ORDER BY o.source_time_ms, o.received_at_utc, o.id""",
            (ticker, since_ms, cutoff_ms, SOURCE, cutoff_iso, at_id, cutoff_iso, at_id, cutoff_ms))
        for minute, group in groupby(rows, key=lambda row: row[0] // 60_000):
            prices = [float(price) for _, price in group]
            start = datetime.fromtimestamp(minute * 60, UTC)
            minutes.append({"candle": {"timestamp": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "open": prices[0],
                                       "high": max(prices), "low": min(prices), "close": prices[-1], "volume": None},
                            "ended": cutoff >= start + timedelta(minutes=1)})
    return aggregate_candles(minutes, "1m", cutoff)


def process_live_account(db_path):
    """Catch up pending orders after a restart and mark completed one-minute candles."""
    from .run_pause import recovery_blocks_order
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
    def unmarked(connection, account):
        # _mark_candles only writes candles that ended after the account's last P&L event (or CSV import) for the
        # symbol, so the read starts one minute before that event (bounded per pass); with none yet, the full history.
        last = _marked_until(connection, account["id"], account["symbol"])
        if not last:
            return None
        moment = datetime.fromisoformat(last)
        moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
        return (moment - timedelta(minutes=1)).replace(second=0, microsecond=0)

    with transaction(db_path) as connection:
        latest_candles = {}
        cutoff = datetime.now(UTC)
        for (book,) in books:
            for receipt, row_id, _, order, observation, price in _live_fills(connection, book):
                if order["side"] == "buy" and recovery_blocks_order(db_path, connection, order["id"]):
                    continue
                account = position(connection, book, order["symbol"])
                if account["shares"]:
                    candles = _live_candles(db_path, account["symbol"], datetime.fromisoformat(receipt), row_id,
                                            since=unmarked(connection, account))
                    _mark_candles(connection, account, candles)
                _fill(connection, account, order, observation, price)
            for account in holdings(connection, book):
                key = (account["symbol"], unmarked(connection, account))
                if key not in latest_candles:
                    latest_candles[key] = _live_candles(db_path, key[0], cutoff, since=key[1])
                _mark_candles(connection, account, latest_candles[key])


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
        owned = ownership(connection, book, symbol, int(account.get("shares") or 0)) if _has_accounts(connection) else None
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
                order["manual"] = order["id"] not in automated and not _exit_engine_order(connection, book, order["id"])
    return {"account": account, "orders": orders, "pnl": pnl, "replays": books, "ownership": owned,
            # in_session: a market order may fill at this trade now
            "last_trade": dict(quote, in_session=_in_session(quote)) if quote and _price(quote["price"]) else None}


CLOSED_PERIOD_DAYS = {"daily": 0, "weekly": 6, "monthly": 29, "all": None}


def closed_positions(db_path, book, period="daily", *, now=None):
    """Aggregate realized gain/loss by ticker across closed equity and local option sells."""
    if period not in CLOSED_PERIOD_DAYS:
        raise ValueError("Choose daily, weekly, monthly, or all.")
    days = CLOSED_PERIOD_DAYS[period]
    today_et = (now or datetime.now(UTC)).astimezone(EASTERN).date()
    cutoff = None if days is None else datetime.combine(today_et - timedelta(days=days), time.min, EASTERN).astimezone(UTC)
    grouped = {}
    if db_path.exists():
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection, connection:
            connection.row_factory = sqlite3.Row
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            lots = {}
            if "opening_positions" in tables:
                for row in connection.execute(
                    "SELECT symbol, shares, basis FROM opening_positions WHERE book = ?", (book,)
                ):
                    lots[row["symbol"]] = [int(row["shares"]), Decimal(row["basis"])]
            # CSV imports change the shares and cost a later sale disposes of; they are never sales themselves.
            imported = connection.execute("""SELECT symbol, quantity, basis, last_order FROM portfolio_adjustments
                WHERE book = ? ORDER BY applied_at DESC, id DESC""", (book,)).fetchall() \
                if "portfolio_adjustments" in tables else []
            if {"paper_orders", "paper_fills"} <= tables:
                for row in connection.execute(
                    """SELECT o.id, o.symbol, o.side, o.quantity, f.price, f.executed_at
                       FROM paper_orders o JOIN paper_fills f ON f.order_id = o.id
                       LEFT JOIN paper_pnl p ON p.account_id = o.account_id AND p.event = 'Fill'
                           AND p.event_key = CAST(o.id AS TEXT)
                       WHERE o.account_id = ? AND o.status = 'filled'
                       ORDER BY +p.id, o.id""",             # as recorded, because the clock can step back
                    (book,),
                ):
                    while imported and imported[-1]["last_order"] < row["id"]:
                        change = imported.pop()
                        shares, basis = lots.get(change["symbol"], [0, Decimal(0)])
                        lots[change["symbol"]] = [max(0, shares + change["quantity"]),
                                                  max(Decimal(0), basis + Decimal(change["basis"]))]
                    symbol = row["symbol"]
                    qty = int(row["quantity"])
                    price = Decimal(row["price"])
                    shares, basis = lots.get(symbol, [0, Decimal(0)])
                    if row["side"] == "buy":
                        lots[symbol] = [shares + qty, basis + qty * price]
                    elif row["side"] == "sell":
                        disposed = Decimal(0) if shares <= 0 else (basis if shares <= qty else basis * qty / shares)
                        proceeds = qty * price
                        gain = proceeds - disposed
                        lots[symbol] = [max(0, shares - qty), max(Decimal(0), basis - disposed)]
                        when = datetime.fromisoformat(row["executed_at"])
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=UTC)
                        if cutoff is None or when >= cutoff:
                            key = (symbol, "EQUITY")
                            entry = grouped.setdefault(key, dict(
                                symbol=symbol, instrument="EQUITY", shares=0, trades=0,
                                cost=Decimal(0), proceeds=Decimal(0), gain=Decimal(0), last_closed_at=row["executed_at"],
                            ))
                            entry["shares"] += qty
                            entry["trades"] += 1
                            entry["cost"] += disposed
                            entry["proceeds"] += proceeds
                            entry["gain"] += gain
                            if row["executed_at"] > entry["last_closed_at"]:
                                entry["last_closed_at"] = row["executed_at"]
            linked = ("sandbox_book" in tables and
                      connection.execute("SELECT 1 FROM sandbox_book WHERE book = ?", (book,)).fetchone() is not None)
            if not linked and "tickets" in tables:
                opt_lots = {}
                for row in connection.execute(
                    """SELECT code, side, qty, price, submitted FROM tickets
                       WHERE book = ? AND status = 'filled' ORDER BY rowid""",
                    (book,),
                ):
                    code = row["code"]
                    qty = int(row["qty"])
                    price = Decimal(row["price"])
                    held, basis = opt_lots.get(code, [0, Decimal(0)])
                    value = price * 100 * qty
                    if row["side"] == "BUY":
                        opt_lots[code] = [held + qty, basis + value]
                    elif row["side"] == "SELL":
                        disposed = Decimal(0) if held <= 0 else (basis if held <= qty else basis * qty / held)
                        gain = value - disposed
                        opt_lots[code] = [max(0, held - qty), max(Decimal(0), basis - disposed)]
                        when = datetime.fromisoformat(row["submitted"])
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=UTC)
                        if cutoff is None or when >= cutoff:
                            key = (code, "OPTION")
                            entry = grouped.setdefault(key, dict(
                                symbol=code, instrument="OPTION", shares=0, trades=0,
                                cost=Decimal(0), proceeds=Decimal(0), gain=Decimal(0), last_closed_at=row["submitted"],
                            ))
                            entry["shares"] += qty
                            entry["trades"] += 1
                            entry["cost"] += disposed
                            entry["proceeds"] += value
                            entry["gain"] += gain
                            if row["submitted"] > entry["last_closed_at"]:
                                entry["last_closed_at"] = row["submitted"]
    items = sorted(grouped.values(), key=lambda item: (item["last_closed_at"], item["symbol"]), reverse=True)
    total_gain = sum((item["gain"] for item in items), Decimal(0))
    total_cost = sum((item["cost"] for item in items), Decimal(0))
    return {
        "book": book,
        "period": period,
        "total_gain": str(total_gain),
        "total_cost": str(total_cost),
        "total_gain_percent": float(100 * total_gain / total_cost) if total_cost > 0 else None,
        "items": [
            {
                "symbol": item["symbol"],
                "instrument": item["instrument"],
                "shares": item["shares"],
                "trades": item["trades"],
                "cost": str(item["cost"]),
                "proceeds": str(item["proceeds"]),
                "gain": str(item["gain"]),
                "gain_percent": float(100 * item["gain"] / item["cost"]) if item["cost"] > 0 else None,
                "last_closed_at": item["last_closed_at"],
            }
            for item in items
        ],
    }
