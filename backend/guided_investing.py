"""Guided Investing (Prompt 93D): passive index-fund and bond allocation for PAPER portfolios.

Four fixed tiers over VTI, VXUS, BND and SGOV, rebalanced in whole shares on a drift band or a calendar cadence, with
uninvested cash deployed to the most underweight funds. No model calls and no stops: every order is a plain market order.

Fills come only from trades already stored in ``observations`` for the current regular session, through the same paper
ledger arithmetic and friction as other local paper orders (paper.submit_order / paper._fill). Nothing here writes a
market price. LIVE accounts are refused. Only the four funds are ever traded; other holdings are left alone.
"""

from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import costs, order_hours, paper, venues
from .bar_reads import last_trade
from .database import BUSY_TIMEOUT_MS
from .timeframes import EASTERN

GUIDED_SYMBOLS = ("VTI", "VXUS", "BND", "SGOV")
GUIDED_FUNDS = {
    "VTI": "US total stock market",
    "VXUS": "International stocks",
    "BND": "US investment-grade bonds",
    "SGOV": "0-3 month Treasury bills",
}
GUIDED_TIERS = {
    "conservative": {"label": "Conservative", "description": "40% stocks, 60% bonds and bills.",
                     "targets": {"VTI": 30, "VXUS": 10, "BND": 45, "SGOV": 15}},
    "moderate": {"label": "Moderate", "description": "60% stocks, 40% bonds and bills.",
                 "targets": {"VTI": 45, "VXUS": 15, "BND": 30, "SGOV": 10}},
    "growth": {"label": "Growth", "description": "80% stocks, 20% bonds and bills.",
               "targets": {"VTI": 60, "VXUS": 20, "BND": 15, "SGOV": 5}},
    "aggressive": {"label": "Aggressive", "description": "95% stocks, 5% bonds.",
                   "targets": {"VTI": 70, "VXUS": 25, "BND": 5, "SGOV": 0}},
}
CADENCE_DAYS = {"quarterly": 90, "semiannual": 182, "annual": 365, "drift_only": None}
DISTRIBUTION_KINDS = ("dividend", "interest", "yield")
MIN_DRIFT_BAND, MAX_DRIFT_BAND = 0.5, 25.0
# A fill needs a stored trade of the running regular session that is at most this old.
QUOTE_MAX_AGE = timedelta(minutes=15)
QUOTE_MAX_SKEW = timedelta(minutes=1)
MAX_PRICE_MOVE = Decimal("0.01")     # between review and apply
BUY_RESERVE = Decimal("1.0025")      # buys are sized with 0.25% to spare, so a small uptick does not strand the apply
MAX_AMOUNT_PER_SHARE = Decimal("1000")
OPEN_POSITION_STATES = "('pending','open','exiting','error','unresolved_exit')"


class GuidedNotFound(ValueError):
    """The portfolio, plan or proposal does not exist."""


class GuidedLiveBlocked(ValueError):
    """A LIVE account was named."""


def is_live_account_id(value) -> bool:
    return str(value).strip().lower().startswith("lv_")


def _now():
    return datetime.now(UTC)


def _reader(db_path):
    connection = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def _moment(value):
    if value is None:
        return _now()
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    elif not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day, tzinfo=UTC)
    if value.tzinfo is None:
        raise ValueError("Times need a timezone.")
    return value.astimezone(UTC)


def _decimal(value, name):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{name} is not a number.") from None
    if not number.is_finite():
        raise ValueError(f"{name} is not a number.")
    return number


def _prices(prices_by_symbol):
    result = {}
    for symbol, value in prices_by_symbol.items():
        if value is None:
            continue
        price = _decimal(value, f"The {symbol} price")
        if price <= 0:
            raise ValueError(f"The {symbol} price must be positive.")
        result[symbol] = price
    return result


def _shares(holdings_by_symbol, symbol):
    shares = holdings_by_symbol.get(symbol, 0)
    if type(shares) is not int or shares < 0:
        raise ValueError(f"{symbol} shares must be a whole number of zero or more.")
    return shares


# ---------------------------------------------------------------- pure math (also used by the behavioral replay)

def compute_drift(holdings_by_symbol, prices_by_symbol, cash, targets, *, drift_band_pct=5.0):
    """Weights of the four funds against their targets. Equity is cash plus the four funds; drift is current - target."""
    prices, cash = _prices(prices_by_symbol), _decimal(cash, "Cash")
    if cash < 0:
        raise ValueError("Cash cannot be negative.")
    band = _decimal(drift_band_pct, "The drift band")
    held = {symbol: _shares(holdings_by_symbol, symbol) for symbol in GUIDED_SYMBOLS}
    missing = [s for s in GUIDED_SYMBOLS if s not in prices and (held[s] or targets.get(s, 0))]
    if missing:
        raise ValueError(f"No price for {', '.join(missing)}.")
    values = {s: held[s] * prices[s] if held[s] else Decimal(0) for s in GUIDED_SYMBOLS}
    equity = cash + sum(values.values())
    positions, drifts = {}, []
    for symbol in GUIDED_SYMBOLS:
        target = Decimal(str(targets.get(symbol, 0)))
        current = values[symbol] * 100 / equity if equity else Decimal(0)
        drifts.append(abs(current - target))
        positions[symbol] = {"shares": held[symbol], "price": str(prices[symbol]) if symbol in prices else None,
                             "value": str(values[symbol]), "current_pct": float(round(current, 4)),
                             "target_pct": float(target), "drift_pct": float(round(current - target, 4))}
    largest = max(drifts)
    return {"equity": str(equity), "cash": str(cash),
            "cash_pct": float(round(cash * 100 / equity, 4)) if equity else 0.0, "positions": positions,
            "max_abs_drift_pct": float(round(largest, 4)), "drift_band_pct": float(band),
            "breach": bool(equity) and largest >= band}


def _whole_share_trades(held, prices, cash, targets, friction, *, buys_only):
    """(trades, cash after): sells first, then buys toward target from the cash on hand. Cash never goes below zero."""
    equity = cash + sum(held[s] * prices[s] for s in GUIDED_SYMBOLS if held[s])
    cost = {s: Decimal(str(round(friction(s, float(prices[s])), 6))) for s in prices}
    gap = {s: equity * Decimal(str(targets.get(s, 0))) / 100 - (held[s] * prices[s] if held[s] else 0)
           for s in GUIDED_SYMBOLS}

    def trade(symbol, side, quantity):
        estimate = prices[symbol] + cost[symbol] if side == "buy" else prices[symbol] - cost[symbol]
        return {"symbol": symbol, "side": side, "quantity": quantity, "price": str(prices[symbol]),
                "estimated_price": str(estimate), "estimated_value": str(estimate * quantity)}

    trades = []
    if not buys_only:
        for symbol in GUIDED_SYMBOLS:
            if held[symbol] and gap[symbol] < 0:
                quantity = min(held[symbol], int((-gap[symbol] / prices[symbol]).to_integral_value(ROUND_DOWN)))
                if quantity:
                    trades.append(trade(symbol, "sell", quantity))
                    cash += quantity * (prices[symbol] - cost[symbol])

    unit = {s: (prices[s] + cost[s]) * BUY_RESERVE for s in prices}
    bought = dict.fromkeys(GUIDED_SYMBOLS, 0)
    spent = Decimal(0)

    def under():
        return sorted((s for s in GUIDED_SYMBOLS if gap[s] > 0), key=lambda s: (-gap[s], GUIDED_SYMBOLS.index(s)))

    def buy(symbol, quantity):
        nonlocal spent
        bought[symbol] += quantity
        spent += quantity * unit[symbol]
        gap[symbol] -= quantity * prices[symbol]

    for symbol in under():                   # whole shares up to the target, most underweight first
        quantity = min(int(gap[symbol] // prices[symbol]), int((cash - spent) // unit[symbol]))
        if quantity > 0:
            buy(symbol, quantity)
    for symbol in under():                   # one more share where that lands closer to the target
        if gap[symbol] * 2 > prices[symbol] and cash - spent >= unit[symbol]:
            buy(symbol, 1)
    for symbol in sorted((s for s in GUIDED_SYMBOLS if bought[s]),
                         key=lambda s: (-bought[s] * prices[s], GUIDED_SYMBOLS.index(s))):
        trades.append(trade(symbol, "buy", bought[symbol]))
        cash -= bought[symbol] * (prices[symbol] + cost[symbol])
    return trades, cash


def evaluate_guided_step(as_of, holdings, prices, cash, *, tier="moderate", drift_band_pct=5.0,
                         last_rebalanced_at=None, rebalance_cadence="quarterly", auto_deploy_cash=True,
                         cash_only=False, targets=None, friction=None):
    """One deterministic decision: which trigger applies and which whole-share trades it makes. Nothing is stored.

    Order of triggers: ``cash_only`` (buys only), a never-rebalanced plan on a calendar cadence, a drift-band breach,
    the calendar cadence, then cash deployment. Calendar cadences count days: 90, 182 or 365."""
    if tier not in GUIDED_TIERS:
        raise ValueError("Choose conservative, moderate, growth or aggressive.")
    if rebalance_cadence not in CADENCE_DAYS:
        raise ValueError("Choose quarterly, semiannual, annual or drift_only.")
    targets = targets or GUIDED_TIERS[tier]["targets"]
    moment, cash = _moment(as_of), _decimal(cash, "Cash")
    drift = compute_drift(holdings, prices, cash, targets, drift_band_pct=drift_band_pct)
    held = {s: drift["positions"][s]["shares"] for s in GUIDED_SYMBOLS}
    days = CADENCE_DAYS[rebalance_cadence]
    due = days is not None and (last_rebalanced_at is None
                                or (moment.date() - _moment(last_rebalanced_at).date()).days >= days)

    if cash_only:
        trigger = "cash_deployment" if auto_deploy_cash else None
    elif due and last_rebalanced_at is None:
        trigger = rebalance_cadence
    elif drift["breach"]:
        trigger = "drift_band"
    elif due:
        trigger = rebalance_cadence
    else:
        trigger = "cash_deployment" if auto_deploy_cash else None

    trades, cash_after = [], cash
    if trigger:
        trades, cash_after = _whole_share_trades(held, _prices(prices), cash, targets, friction or costs.fill_friction,
                                                 buys_only=trigger == "cash_deployment")
    after = dict(held)
    for item in trades:
        after[item["symbol"]] += item["quantity"] if item["side"] == "buy" else -item["quantity"]
    return {"trigger": trigger if trades else None, "needs_action": bool(trades), "trades": trades, "drift": drift,
            "cash_after": str(cash_after), "holdings_after": after, "rebalance_due": due}


# ---------------------------------------------------------------- stored quotes and the paper book

def _qualifies(traded, moment):
    age = moment - traded
    return order_hours.session_trade(traded, moment) and -QUOTE_MAX_SKEW <= age <= QUOTE_MAX_AGE


def _quote(connection, symbol, moment):
    row = last_trade(connection, symbol)
    if row is None:
        return None
    price = paper._price(row["price"])
    if price is None:
        return None
    traded = datetime.fromtimestamp(row["source_time_ms"] / 1000, UTC)
    return {"row": row, "price": price, "traded_at": traded, "fresh": _qualifies(traded, moment)}


def stored_quotes(db_path, symbols=GUIDED_SYMBOLS, *, as_of=None):
    """{symbol: {price, traded_at, fresh} or None} from the trades already stored. ``fresh`` means it can fill now."""
    moment = _moment(as_of)
    with _reader(db_path) as connection:
        found = {symbol: _quote(connection, symbol, moment) for symbol in symbols}
    return {symbol: quote and {"price": str(quote["price"]), "traded_at": quote["traded_at"].isoformat(),
                               "fresh": quote["fresh"]} for symbol, quote in found.items()}


def guided_watch_symbols(db_path):
    """The symbols the quote feed should record while any guided plan is active."""
    try:
        with _reader(db_path) as connection:
            active = connection.execute("SELECT 1 FROM guided_plans WHERE status='active' LIMIT 1").fetchone()
    except sqlite3.Error:
        return set()
    return set(GUIDED_SYMBOLS) if active else set()


def _paper_book(connection, book):
    """The owning profile of a local paper portfolio. Refuses LIVE ids, unknown, replay and Webull-linked books."""
    if is_live_account_id(book):
        raise GuidedLiveBlocked("Guided Investing is for paper portfolios only.")
    row = connection.execute("SELECT p.profile_id, a.cursor_id FROM paper_portfolios p "
                             "JOIN paper_accounts a ON a.id=p.id WHERE p.id=?", (book,)).fetchone()
    if row is None:
        raise GuidedNotFound("Paper portfolio not found.")
    if row["cursor_id"] is not None:
        raise ValueError("A replay ledger cannot use Guided Investing.")
    if venues.linked(connection, book):
        raise ValueError("Guided Investing uses the local paper ledger. This portfolio is linked to Webull paper.")
    return row["profile_id"]


def _require_no_automation(connection, book):
    placeholders = ",".join("?" for _ in GUIDED_SYMBOLS)
    if (connection.execute("SELECT 1 FROM paper_automation_runs WHERE book=? AND enabled=1", (book,)).fetchone()
            or connection.execute(f"SELECT 1 FROM automation_positions WHERE book=? AND symbol IN ({placeholders}) "
                                  f"AND status IN {OPEN_POSITION_STATES}", (book, *GUIDED_SYMBOLS)).fetchone()):
        raise ValueError("Stop this portfolio's automation and close its positions before using Guided Investing.")


def _holdings(connection, book):
    """(shares of the four funds, symbols held outside the plan, cash)."""
    account = connection.execute("SELECT cash FROM paper_accounts WHERE id=?", (book,)).fetchone()
    held = {row["symbol"]: row["shares"] for row in paper.holdings(connection, book)}
    return ({symbol: held.get(symbol, 0) for symbol in GUIDED_SYMBOLS},
            sorted(set(held) - set(GUIDED_SYMBOLS)), account["cash"])


# ---------------------------------------------------------------- plans

def _plan(row):
    if row is None:
        return None
    plan = dict(row)
    plan["targets"] = json.loads(plan.pop("targets_json"))
    plan["auto_deploy_cash"] = bool(plan["auto_deploy_cash"])
    return plan


def _current_plan(connection, book):
    return _plan(connection.execute("SELECT * FROM guided_plans WHERE book=? AND status IN ('active','paused') "
                                    "ORDER BY created_at DESC, rowid DESC LIMIT 1", (book,)).fetchone())


def _supersede(connection, book):
    connection.execute("UPDATE guided_rebalance_proposals SET status='superseded' "
                       "WHERE book=? AND status='proposed'", (book,))


def create_or_update_plan(db_path, *, book, profile_id, tier, drift_band_pct=5.0, rebalance_cadence="quarterly",
                          auto_deploy_cash=True):
    """Save the one active plan of a paper portfolio. A new tier archives the old plan and starts a fresh one."""
    book, profile_id = str(book), str(profile_id)
    if is_live_account_id(book):
        raise GuidedLiveBlocked("Guided Investing is for paper portfolios only.")
    if tier not in GUIDED_TIERS:
        raise ValueError("Choose conservative, moderate, growth or aggressive.")
    if rebalance_cadence not in CADENCE_DAYS:
        raise ValueError("Choose quarterly, semiannual, annual or drift_only.")
    if (isinstance(drift_band_pct, bool) or not isinstance(drift_band_pct, (int, float))
            or not MIN_DRIFT_BAND <= drift_band_pct <= MAX_DRIFT_BAND):
        raise ValueError(f"The drift band must be between {MIN_DRIFT_BAND}% and {MAX_DRIFT_BAND:g}%.")
    targets = json.dumps(GUIDED_TIERS[tier]["targets"], separators=(",", ":"))
    with paper.transaction(db_path) as connection:
        if _paper_book(connection, book) != profile_id:
            raise ValueError("That portfolio belongs to a different profile.")
        _require_no_automation(connection, book)
        now = paper.stamp(_now())
        current = _current_plan(connection, book)
        _supersede(connection, book)
        if current and current["tier"] == tier:
            connection.execute(
                "UPDATE guided_plans SET targets_json=?, drift_band_pct=?, rebalance_cadence=?, auto_deploy_cash=?, "
                "status='active', updated_at=? WHERE id=?",
                (targets, float(drift_band_pct), rebalance_cadence, int(bool(auto_deploy_cash)), now, current["id"]))
        else:
            connection.execute("UPDATE guided_plans SET status='archived', updated_at=? "
                               "WHERE book=? AND status<>'archived'", (now, book))
            connection.execute(
                "INSERT INTO guided_plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?)",
                (str(uuid4()), book, profile_id, tier, targets, float(drift_band_pct), rebalance_cadence,
                 int(bool(auto_deploy_cash)), now, now))
        return _current_plan(connection, book)


def get_plan(db_path, book):
    with _reader(db_path) as connection:
        return _current_plan(connection, str(book))


def pause_plan(db_path, book):
    book = str(book)
    with paper.transaction(db_path) as connection:
        _paper_book(connection, book)
        current = _current_plan(connection, book)
        if current is None:
            raise GuidedNotFound("This portfolio has no guided plan.")
        _supersede(connection, book)
        connection.execute("UPDATE guided_plans SET status='paused', updated_at=? WHERE id=?",
                           (paper.stamp(_now()), current["id"]))
        return _current_plan(connection, book)


# ---------------------------------------------------------------- proposals

def _proposal(row):
    result = dict(row)
    result["trades"] = json.loads(result.pop("trades_json"))
    result["drift"] = json.loads(result.pop("drift_json"))
    return result


def build_rebalance_proposal(db_path, *, plan_id, prices_by_symbol, as_of_utc=None, cash_only=False):
    """Decide what the plan needs at these prices and store it for review. A newer review replaces an older one."""
    moment = _moment(as_of_utc)
    with paper.transaction(db_path) as connection:
        plan = _plan(connection.execute("SELECT * FROM guided_plans WHERE id=?", (str(plan_id),)).fetchone())
        if plan is None:
            raise GuidedNotFound("Guided plan not found.")
        if plan["status"] != "active":
            raise ValueError("This guided plan is not active.")
        book = plan["book"]
        _paper_book(connection, book)
        _require_no_automation(connection, book)
        held, _, cash = _holdings(connection, book)
        step = evaluate_guided_step(
            moment, held, prices_by_symbol, cash, tier=plan["tier"], targets=plan["targets"],
            drift_band_pct=plan["drift_band_pct"], last_rebalanced_at=plan["last_rebalanced_at"],
            rebalance_cadence=plan["rebalance_cadence"], auto_deploy_cash=plan["auto_deploy_cash"],
            cash_only=cash_only)
        _supersede(connection, book)
        drift = {**step["drift"], "cash_after": step["cash_after"], "holdings_after": step["holdings_after"]}
        result = {"id": None, "plan_id": plan["id"], "book": book, "as_of_utc": paper.stamp(moment),
                  "trigger_reason": step["trigger"], "trades": step["trades"], "drift": drift, "status": None,
                  "needs_action": step["needs_action"]}
        if step["trades"]:
            result.update(id=str(uuid4()), status="proposed")
            connection.execute(
                "INSERT INTO guided_rebalance_proposals VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?, NULL)",
                (result["id"], plan["id"], book, result["as_of_utc"], step["trigger"],
                 json.dumps(step["trades"], separators=(",", ":")), json.dumps(drift, separators=(",", ":")),
                 paper.stamp(_now())))
        return result


def get_proposal(db_path, proposal_id):
    with _reader(db_path) as connection:
        row = connection.execute("SELECT * FROM guided_rebalance_proposals WHERE id=?",
                                 (str(proposal_id),)).fetchone()
    return _proposal(row) if row else None


def _fill_quotes(connection, trades, reviewed, moment):
    """The stored trade each order fills at. Any missing, stale or moved price refuses the whole proposal."""
    quotes, problems = {}, []
    for item in trades:
        symbol = item["symbol"]
        quote = _quote(connection, symbol, moment)
        if quote is None or not quote["fresh"]:
            problems.append(f"{symbol} has no trade from the current regular session in the last "
                            f"{int(QUOTE_MAX_AGE.total_seconds() // 60)} minutes.")
            continue
        for price in (Decimal(item["price"]), reviewed.get(symbol)):
            if price is None or abs(quote["price"] - price) > price * MAX_PRICE_MOVE:
                problems.append(f"{symbol} moved more than 1% or has no reviewed price. Review again.")
                break
        quotes[symbol] = quote["row"]
    if problems:
        raise ValueError(" ".join(problems) + " Nothing was traded.")
    return quotes


def execute_proposal(db_path, *, proposal_id, prices_by_symbol, as_of_utc=None):
    """Fill a reviewed proposal in one transaction, sells before buys. All of it fills or none of it does."""
    moment, reviewed = _moment(as_of_utc), _prices(prices_by_symbol)
    with paper.transaction(db_path) as connection:
        row = connection.execute("SELECT * FROM guided_rebalance_proposals WHERE id=?",
                                 (str(proposal_id),)).fetchone()
        if row is None:
            raise GuidedNotFound("Rebalance proposal not found.")
        proposal = _proposal(row)
        if proposal["status"] == "executed":
            raise ValueError("This rebalance was already applied.")
        if proposal["status"] != "proposed":
            raise ValueError("This rebalance was replaced. Review again.")
        book = proposal["book"]
        _paper_book(connection, book)
        _require_no_automation(connection, book)
        plan = _current_plan(connection, book)
        if not plan or plan["id"] != proposal["plan_id"] or plan["status"] != "active":
            raise ValueError("The guided plan changed. Review again.")
        held, _, _ = _holdings(connection, book)
        if held != {s: proposal["drift"]["positions"][s]["shares"] for s in GUIDED_SYMBOLS}:
            raise ValueError("Holdings changed since this review. Review again.")
        placeholders = ",".join("?" for _ in GUIDED_SYMBOLS)
        if connection.execute(f"SELECT 1 FROM paper_orders WHERE account_id=? AND status='pending' "
                              f"AND symbol IN ({placeholders})", (book, *GUIDED_SYMBOLS)).fetchone():
            raise ValueError("A working order exists for one of these funds. Cancel it or let it finish first.")
        trades = sorted(proposal["trades"], key=lambda item: item["side"] != "sell")
        quotes = _fill_quotes(connection, trades, reviewed, moment)

        orders = []
        for item in trades:
            symbol, side = item["symbol"], item["side"]
            order = paper.submit_order(connection, book, symbol, side,
                                       f"guided:{proposal['id']}:{side}:{symbol}", item["quantity"], None)
            if order["status"] == "pending":
                paper._fill(connection, paper.position(connection, book, symbol), order, quotes[symbol],
                            paper._price(quotes[symbol]["price"]))
            filled = connection.execute("SELECT o.status, o.reason, f.price FROM paper_orders o "
                                        "LEFT JOIN paper_fills f ON f.order_id=o.id WHERE o.id=?",
                                        (order["id"],)).fetchone()
            if filled["status"] != "filled":      # raising rolls back every fill above
                raise ValueError(f"{side.title()} {symbol}: {filled['reason'] or 'not filled.'} Nothing was traded.")
            orders.append({"order_id": order["id"], "symbol": symbol, "side": side, "quantity": item["quantity"],
                           "price": filled["price"]})

        executed_at = paper.stamp(moment)
        connection.execute("UPDATE guided_rebalance_proposals SET status='executed', executed_at=? WHERE id=?",
                           (executed_at, proposal["id"]))
        # A cash deployment is not a rebalance: regular deposits must not keep postponing the scheduled one.
        rebalanced = proposal["trigger_reason"] != "cash_deployment" or plan["last_rebalanced_at"] is None
        connection.execute("UPDATE guided_plans SET last_rebalanced_at=?, updated_at=? WHERE id=?",
                           (executed_at if rebalanced else plan["last_rebalanced_at"],
                            paper.stamp(_now()), plan["id"]))
        cash = connection.execute("SELECT cash FROM paper_accounts WHERE id=?", (book,)).fetchone()["cash"]
    return {"id": proposal["id"], "book": book, "status": "executed", "executed_at": executed_at,
            "trigger_reason": proposal["trigger_reason"], "orders": orders, "cash": cash}


# ---------------------------------------------------------------- distributions

def _entitled_shares(connection, book, symbol, held, ex_date):
    """Shares held before the ex-date: today's shares with later fills reversed. Later CSV imports are not traced."""
    if ex_date is None:
        return held
    start = datetime.combine(ex_date, datetime.min.time(), EASTERN).astimezone(UTC)
    for side, quantity in connection.execute(
            "SELECT o.side, o.quantity FROM paper_orders o JOIN paper_fills f ON f.order_id=o.id "
            "WHERE o.account_id=? AND o.symbol=? AND f.executed_at>=?", (book, symbol, paper.stamp(start))):
        held += -quantity if side == "buy" else quantity
    return max(0, held)


def record_and_credit_distribution(db_path, *, book, symbol, kind, pay_date, amount_per_share, ex_date=None,
                                   credited_at=None):
    """Add a fund distribution to the portfolio's cash once per (book, symbol, kind, pay_date)."""
    book, symbol = str(book), str(symbol).strip().upper()
    if symbol not in GUIDED_SYMBOLS:
        raise ValueError("Distributions are recorded for VTI, VXUS, BND or SGOV.")
    if kind not in DISTRIBUTION_KINDS:
        raise ValueError("Choose dividend, interest or yield.")
    pay = date.fromisoformat(str(pay_date))
    ex = None if ex_date is None else date.fromisoformat(str(ex_date))
    if ex and ex > pay:
        raise ValueError("The ex-date cannot be after the pay date.")
    amount = _decimal(amount_per_share, "The amount per share")
    if not 0 < amount <= MAX_AMOUNT_PER_SHARE:
        raise ValueError("Enter an amount per share above 0 and at most 1000.")
    moment = _moment(credited_at)
    if pay > moment.astimezone(EASTERN).date():
        raise ValueError("The pay date has not arrived yet.")
    with paper.transaction(db_path) as connection:
        _paper_book(connection, book)
        # A credit is not a contribution, so a running automation's day baseline would read it as a trading gain.
        _require_no_automation(connection, book)
        prior = connection.execute("SELECT * FROM distributions WHERE book=? AND symbol=? AND kind=? AND pay_date=?",
                                   (book, symbol, kind, pay.isoformat())).fetchone()
        if prior:
            if Decimal(str(prior["amount_per_share"])) != Decimal(str(float(amount))):
                raise ValueError("This distribution was already recorded with a different amount.")
            return {**dict(prior), "created": False}
        held = paper.position(connection, book, symbol)["shares"]
        shares = _entitled_shares(connection, book, symbol, held, ex)
        if not shares:
            raise ValueError(f"This portfolio had no {symbol} shares to receive the distribution.")
        total = shares * amount
        cash = Decimal(connection.execute("SELECT cash FROM paper_accounts WHERE id=?", (book,)).fetchone()["cash"])
        connection.execute("UPDATE paper_accounts SET cash=? WHERE id=?", (str(cash + total), book))
        row = connection.execute(
            "INSERT INTO distributions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *",
            (str(uuid4()), book, symbol, kind, ex and ex.isoformat(), pay.isoformat(), float(amount), shares,
             float(total), paper.stamp(moment))).fetchone()
        return {**dict(row), "created": True}


def list_distributions(db_path, book, *, limit=50):
    with _reader(db_path) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM distributions WHERE book=? ORDER BY pay_date DESC, credited_at DESC LIMIT ?",
            (str(book), max(1, min(int(limit), 500))))]


# ---------------------------------------------------------------- what the page shows

def _open_review(check, proposals, held, prices, cash):
    """The id of the stored review that still answers what the plan needs, or None.

    One made for other shares, other cash, another kind of trade, or prices further away than an apply accepts would be
    refused or would contradict the status, so the page offers a new review instead."""
    found = next((item for item in proposals if item["status"] == "proposed"), None)
    if found is None or not check["needs_action"]:
        return None
    seen = found["drift"]
    current = ((found["trigger_reason"] == "cash_deployment") == (check["trigger"] == "cash_deployment")
               and {symbol: position["shares"] for symbol, position in seen["positions"].items()} == held
               and _decimal(seen["cash"], "Cash") == _decimal(cash, "Cash")
               and all(abs(_decimal(prices[item["symbol"]], "The price") - Decimal(item["price"]))
                       <= Decimal(item["price"]) * MAX_PRICE_MOVE for item in found["trades"]))
    return found["id"] if current else None


def plan_check(plan, held, prices, cash, missing, proposals=(), *, as_of=None):
    """Where the plan stands and what a review would propose now. Decides exactly like a review; stores nothing.

    ``state`` is paused, no_price, not_funded, rebalance, cash_ready, no_trade or on_target. ``no_trade``: a fund is past
    the drift limit but no whole-share trade fits, as in a small portfolio. ``next_rebalance_on`` is the first day the
    calendar asks for a rebalance: None before the first one and on a plan without a calendar."""
    moment, days, last = _moment(as_of), CADENCE_DAYS[plan["rebalance_cadence"]], plan["last_rebalanced_at"]
    next_on = _moment(last).date() + timedelta(days=days) if last and days else None
    check = {"state": "paused", "trigger": None, "needs_action": False, "buy_total": "0", "open_review": None,
             "rebalance_due": days is not None and (next_on is None or moment.date() >= next_on),
             "next_rebalance_on": next_on and next_on.isoformat()}
    if plan["status"] != "active":
        return check
    if missing:
        return {**check, "state": "no_price"}
    step = evaluate_guided_step(
        moment, held, prices, cash, tier=plan["tier"], targets=plan["targets"],
        drift_band_pct=plan["drift_band_pct"], last_rebalanced_at=last,
        rebalance_cadence=plan["rebalance_cadence"], auto_deploy_cash=plan["auto_deploy_cash"])
    if not any(held.values()):
        state = "not_funded"
    elif step["needs_action"]:
        state = "cash_ready" if step["trigger"] == "cash_deployment" else "rebalance"
    else:
        state = "no_trade" if step["drift"]["breach"] else "on_target"
    buys = sum((Decimal(item["estimated_value"]) for item in step["trades"] if item["side"] == "buy"), Decimal(0))
    check.update(state=state, trigger=step["trigger"], needs_action=step["needs_action"], buy_total=str(buys))
    return {**check, "open_review": _open_review(check, proposals, held, prices, cash)}


def plan_overview(db_path, book, *, as_of_utc=None):
    """The plan, the funds held against it, recent reviews and distributions. Read only."""
    book, moment = str(book), _moment(as_of_utc)
    quotes = stored_quotes(db_path, as_of=moment)
    with _reader(db_path) as connection:
        connection.execute("BEGIN")
        _paper_book(connection, book)
        plan = _current_plan(connection, book)
        held, other, cash = _holdings(connection, book)
        proposals = [_proposal(row) for row in connection.execute(
            "SELECT * FROM guided_rebalance_proposals WHERE book=? ORDER BY created_at DESC, rowid DESC LIMIT 10", (book,))]
    prices = {symbol: quote["price"] for symbol, quote in quotes.items() if quote}
    drift, missing, check = None, [], None
    if plan:
        missing = [s for s in GUIDED_SYMBOLS if s not in prices and (held[s] or plan["targets"].get(s, 0))]
        if not missing:
            drift = compute_drift(held, prices, cash, plan["targets"], drift_band_pct=plan["drift_band_pct"])
        check = plan_check(plan, held, prices, cash, missing, proposals, as_of=moment)
    return {"book": book, "plan": plan, "check": check, "cash": cash, "holdings": held, "other_holdings": other,
            "quotes": quotes, "drift": drift, "missing_prices": missing, "proposals": proposals,
            "distributions": list_distributions(db_path, book)}
