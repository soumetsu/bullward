"""Owner-entered LIVE orders (Prompt 87 E-be), locked. The only module that may import the brokers' write transports.

Five locks stand before every order: (1) ``LIVE_EXECUTION_ACTIVATION_ALLOWED`` below, (2) ``BULLWARD_LIVE_EXECUTION=1`` in
``.env`` itself, (3) the owner's activation of the account, (4) a confirmation of the exact order within 60 seconds and (5)
the kill switch, which stops entries and never an exit. Cancelling needs locks 1 and 2. While lock 1 is off nothing here
reaches a transport. No model is asked anything in this module.

An order is an intent: ``prepared`` by the ticket, claimed once by the confirmation, written as ``dispatching`` before the
request leaves, then ``accepted``, ``rejected`` or ``unknown``. An ``unknown`` order is never sent again: the broker's own
order list settles it, or the owner does. Everything the owner is shown about fills comes from the broker. SQLite work runs
in threads and no transaction is open during a request. Use it from the app's event loop."""
import asyncio
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal
from hashlib import sha256
import json
import logging
import math
import os
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException

from . import risk, schwab, settings
from .brokers import schwab_orders as _schwab_orders, webull_orders as _webull_orders
from .brokers.base import TERMINAL, ConnectionState as State, Leg, Order
from .brokers.identity import IdentityError
from .brokers.redaction import redact
from .brokers.routes import public
from .brokers.service import CONNECTED, get_service
from .imports import _reading
from .live_accounts import _text, instrument
from .paper import stamp, transaction
from .timeframes import EASTERN, session_bounds

log = logging.getLogger("bullward.live_execution")

# Lock 1. A code change that the owner approves is the only way to turn it on (AGENTS.md, real-money checklist).
LIVE_EXECUTION_ACTIVATION_ALLOWED = False

KILL_SETTINGS = ("BULLWARD_LIVE_KILL_SWITCH", "SCHWAB_KILL_SWITCH")
_TRANSPORTS = {"schwab": _schwab_orders.SchwabOrders, "webull": _webull_orders.WebullOrders}
CONSENT_SECONDS = 60
LIQUIDATE_SECONDS = 600                         # how long a confirmed liquidation may take to send its orders
TYPED_NOTIONAL, TYPED_EQUITY_PCT = Decimal(1000), Decimal(5)        # above either one, the owner types the order
OPTION_FEE_PER_CONTRACT, STOCK_COMMISSION = Decimal("0.65"), Decimal(0)     # Schwab's online prices
MAX_EXPOSURE_PCT = Decimal(100)                 # all positions and open buys, of equity: no borrowed money
CLOSE_BEFORE, EARLY_CLOSE_LEAD, ALERT_LEAD = time(15, 30), timedelta(minutes=30), timedelta(minutes=10)
MARKET_CUSHION = Decimal("1.02")                # how far a market buy may move between the review and the confirmation
MATCH_WINDOW = timedelta(seconds=120)           # around the dispatch, for finding an order whose answer was lost
FOLLOW_READS, FOLLOW_SECONDS = 3, 1.0           # until the broker lists an order, and says how a cancelled one ended
RECORD_WAITS = (0.2, 1.0)                       # before each further try to save the broker's answer
# How long after a fill Schwab's positions may still be without it, at most. To be measured at Gate D-RO.
POSITIONS_LAG = timedelta(seconds=120)
CLOCK_SLACK = timedelta(seconds=3)              # how far a clock may be off before the times of fills mean nothing
EXTENDED_HOURS = timedelta(hours=4)             # after the regular close, an order entered at Schwab can still fill
EVERYTHING = Decimal(10**9)                     # sold, when an order does not say how much
RECENTLY_SENT = timedelta(minutes=15)           # longer than any confirmation can wait and a request can take
RECENT = 50
# Shown next to the empty limits form. They are never applied by themselves.
SUGGESTED_LIMITS = dict(max_order_notional="1000", max_market_notional="500", max_position_pct="10", max_open_orders=5,
                        daily_loss_pct="2", options_allowed=False)
LIMITS = tuple(SUGGESTED_LIMITS)
FINAL = ("void", "rejected", "filled", "cancelled", "expired")
_FINAL = f"({', '.join(repr(state) for state in FINAL)})"
OTHER_ASSETS = {"fixed_income", "mutual_fund", "cash_equivalent", "currency"}       # Schwab's names, in lower case
BUYS = {"BUY", "BUY_TO_OPEN", "BUY_TO_COVER", "BUY_TO_CLOSE"}
SELLS = {"SELL", "SELL_TO_CLOSE", "SELL_SHORT", "SELL_TO_OPEN", "SELL_SHORT_EXEMPT"}
REFUSED = {"sell_short": "Short selling is not available.", "buy_to_cover": "Short positions are not traded here.",
           "sell_to_open": "Writing options is not available.", "buy_to_close": "Short positions are not traded here."}

_ready: set[str] = set()                # databases whose unfinished orders were settled after this process started
_sending: Counter = Counter()           # orders this process is admitting or sending right now
_tasks: set[asyncio.Task] = set()       # keeps them alive when the request that asked goes away
_order_ids: dict[str, tuple] = {}       # intent -> (Schwab's own order id, when): memory only, for ``MATCH_WINDOW``
_sales: dict[str, dict] = {}            # account -> {instrument: _Sales}, see "what the positions may not show yet"
_looked: dict[str, tuple] = {}          # account -> (when its last complete read began, wall clock minus monotonic clock)
_sales_lock = Lock()


def _now():
    return datetime.now(UTC)


def _money(value):
    return None if value is None else format(value.quantize(Decimal("0.01")), "f")


# ------------------------------------------------------------------------------- locks

def _killed_by_setting():
    """A kill switch counts wherever it is set, and any value but an explicit "off" sets it."""
    return [name for name in KILL_SETTINGS if any(
        value.strip().lower() not in ("", "0", "false", "no", "off")
        for value in (os.environ.get(name, ""), settings.file_setting(name)))]


def _state(db, scope):
    return db.execute("SELECT * FROM live_execution_state WHERE scope=?", (scope,)).fetchone()


def _kill_reason(db):
    """Why entries are stopped everywhere, or None. A missing row counts as a kill."""
    if names := _killed_by_setting():
        return f"{' and '.join(names)} is set."
    row = _state(db, "global")
    return None if row and not row["killed"] else "The kill switch is on."


def _limits(db, account):
    row = db.execute("SELECT * FROM live_risk_limits WHERE account=?", (account,)).fetchone()
    return row and {**{name: row[name] for name in LIMITS}, "options_allowed": bool(row["options_allowed"])}


def _activation_problem(db, account):
    row = _state(db, account["id"])
    if row is None or row["activated_at"] is None:
        return "This account is not activated for live orders."
    if row["generation"] != account["generation"]:
        return "The brokerage was connected again. Activate the account again."
    if json.loads(row["limits"]) != _limits(db, account["id"]):
        return "The limits changed. Activate the account again."
    return None


def _locks(path, db, account=None, role="entry"):
    """The locks for an order of this account (or for a cancel, without one), except the per-order confirmation."""
    rows = [("code", "Live execution in the code", LIVE_EXECUTION_ACTIVATION_ALLOWED is True,
             "Live execution is locked in the code."),
            ("setting", "BULLWARD_LIVE_EXECUTION in .env", settings.file_setting("BULLWARD_LIVE_EXECUTION") == "1",
             "BULLWARD_LIVE_EXECUTION is not 1 in the .env file.")]
    if account is not None:
        problem = _activation_problem(db, account)
        rows.append(("account", "Account activation", problem is None, problem))
    if role == "entry":
        problem = _kill_reason(db)
        rows.append(("kill", "Kill switch released", problem is None, problem))
        if account is not None:
            state = _state(db, account["id"])
            rows.append(("rearm", "Entries re-armed", bool(state) and not state["rearm_needed"],
                         "Buying stays blocked after an activation, a restart or a kill until you re-arm this account."))
    if str(path) not in _ready:
        rows.append(("recovery", "Startup check", False,
                     "Unfinished orders were not checked since the start. Restart the backend."))
    return [dict(id=key, name=name, open=bool(is_open), detail=None if is_open else detail)
            for key, name, is_open, detail in rows]


def _require_locks(path, db, account=None, role="entry", done="No order was sent."):
    if closed := [lock for lock in _locks(path, db, account, role) if not lock["open"]]:
        raise HTTPException(423, dict(message=f"Live execution is locked. {done}", locks=closed))


# ------------------------------------------------------------------------------- accounts and the ledger

def _account(db, profile, account, *, trading=True):
    """The profile's linked broker account with the generation of its connection: when the login's owner connected it."""
    row = db.execute("""SELECT a.*, b.connected_at AS generation FROM live_accounts a LEFT JOIN broker_bindings b
                        ON b.provider=a.provider AND b.token_owner=a.profile AND b.connected_at IS NOT NULL
                        WHERE a.id=? AND a.profile=?""", (account, profile)).fetchone()
    if row is None:
        raise HTTPException(404, "LIVE account not found.")
    if row["kind"] != "broker":
        raise HTTPException(409, "This account is tracked by hand. Orders are placed at its broker.")
    if row["status"] != "active" or row["generation"] is None:
        raise HTTPException(409, "This brokerage account is not connected.")
    if trading and row["provider"] != "schwab":
        raise HTTPException(409, _webull_orders.UNAVAILABLE)
    return row


def _load(path, profile, account, *, trading=True):
    with _reading(path) as db:
        return _account(db, profile, account, trading=trading)


def _event(db, intent, before, after, reason, broker_status=None):
    db.execute("INSERT INTO live_order_events (intent, from_state, to_state, reason, broker_status, at) VALUES (?,?,?,?,?,?)",
               (intent, before, after, redact(reason)[:300], broker_status and redact(broker_status)[:40], stamp(_now())))


def _move(db, row, state, reason, broker_status=None, **values):
    """One transition with its event. A final state releases the reservation."""
    now = stamp(_now())
    values.update(state=state, updated_at=now, **({"released_at": now} if state in FINAL else {}))
    changed = db.execute(f"UPDATE live_order_intents SET {', '.join(f'{name}=?' for name in values)} WHERE id=? AND state=?",
                         (*values.values(), row["id"], row["state"])).rowcount
    if changed:
        _event(db, row["id"], row["state"], state, reason, broker_status)
    return bool(changed)


def _void(db, where, values, reason):
    for row in _unfinished(db, "prepared", where, values):
        _move(db, row, "void", reason)


def _unfinished(db, state, where="1", values=()):
    """Read through the partial index of unfinished orders, never through the whole history."""
    return db.execute(f"SELECT * FROM live_order_intents INDEXED BY live_intents_open WHERE state=? AND state NOT IN {_FINAL} AND {where}",
                      (state, *values)).fetchall()


def _open_rows(db, account):
    return db.execute(f"SELECT * FROM live_order_intents INDEXED BY live_intents_open WHERE account=? AND "
                      f"state<>'prepared' AND state NOT IN {_FINAL} ORDER BY created_at", (account,)).fetchall()


def _settle_orphans(db, account):
    """An order that no task of this process is sending any more, and whose answer was not saved: its outcome is unknown.
    Its quantity stays reserved, and the rest of the account can go on."""
    for row in _unfinished(db, "dispatching", "account=?", (account,)):
        if not _sending[row["id"]]:
            _move(db, row, "unknown", "Schwab's answer to this order was not recorded.")


def _intent(db, profile, intent):
    row = db.execute("SELECT * FROM live_order_intents WHERE id=? AND profile=?", (intent, profile)).fetchone()
    if row is None:
        raise HTTPException(404, "LIVE order not found.")
    return row


SHOWN = ("id", "account", "role", "instrument", "asset_type", "side", "effect", "quantity", "order_type", "limit_price",
         "stop_price", "time_in_force", "state", "broker_ref", "filled_quantity", "average_price", "consent_expires_at",
         "created_at", "dispatched_at", "updated_at")


def _shown(db, row):
    events = db.execute("SELECT from_state, to_state, reason, broker_status, at FROM live_order_events WHERE intent=? ORDER BY id",
                        (row["id"],))
    return {**{name: row[name] for name in SHOWN}, "events": [dict(event) for event in events]}


def recover(path):
    """At every start, before anything can be sent: an order that was on its way when the process ended has an unknown
    outcome, unconfirmed orders lapse, and entries wait for the owner to re-arm them."""
    with transaction(path) as db:
        for row in _unfinished(db, "dispatching"):
            _move(db, row, "unknown", "Bullward stopped before Schwab's answer was recorded.")
        _void(db, "1", (), "Bullward restarted before this order was sent.")
        db.execute("UPDATE live_execution_state SET rearm_needed=1, updated_at=? WHERE activated_at IS NOT NULL",
                   (stamp(_now()),))
    _ready.add(str(path))


# ------------------------------------------------------------------------------- the ticket

def ticket(side, name, quantity, order_type, limit_price, stop_price, time_in_force, session, legs):
    """A checked order without any account data. Anything outside the owner's scope is a plain refusal."""
    if legs:
        raise ValueError("Spreads and other orders with several legs are not available.")
    if side in REFUSED:
        raise ValueError(REFUSED[side])
    if session != "normal":
        raise ValueError("Orders outside regular hours are not available.")
    fields = instrument(name)
    if set(fields["instrument"]) & set(".-"):
        raise ValueError("Tickers with a dot or a dash are not available for live orders yet.")
    entry, option = side == "buy", fields["asset_type"] == "option"
    if entry and order_type not in ("limit", "market"):
        raise ValueError("Buy orders are limit or market orders. Stop orders protect a holding.")
    if entry and time_in_force != "day":
        raise ValueError("Buy orders are good for the day only.")
    for price, wanted, label in ((limit_price, order_type in ("limit", "stop_limit"), "limit"),
                                 (stop_price, order_type in ("stop", "stop_limit"), "stop")):
        if (price is not None) != wanted:
            raise ValueError(f"Enter a {label} price." if wanted else f"This order type has no {label} price.")
        if price is not None and (price <= 0 or price != price.quantize(
                Decimal("0.01") if option or price >= 1 else Decimal("0.0001"))):
            raise ValueError(f"The {label} price must be above zero and in whole cents.")
    if order_type == "stop_limit" and limit_price > stop_price:
        raise ValueError("The limit price of a protective stop must not be above its stop price.")
    return dict(role="entry" if entry else "exit", instrument=fields["instrument"], asset_type=fields["asset_type"],
                side=side, effect="open" if entry else "close", quantity=quantity, order_type=order_type,
                limit_price=_text(limit_price, 4), stop_price=_text(stop_price, 4), time_in_force=time_in_force,
                trading_session="normal")


def _multiplier(order):
    return 100 if order["asset_type"] == "option" else 1


def _option(order):
    """(underlying, expiry date) of a contract, or (the ticker, None)."""
    if order["asset_type"] != "option":
        return order["instrument"], None
    fields = instrument(order["instrument"])
    return fields["underlying"], date.fromisoformat(fields["expiry"])


def _describe(order):
    return f"{order['side'].upper()} {order['quantity']} {order['instrument']}"


# ------------------------------------------------------------------------------- fresh facts

@dataclass(frozen=True)
class Facts:
    """What the broker and the market said for one decision. A section that was not read anew is None."""
    begun: datetime
    account_type: str = "unknown"
    options_level: str | None = None
    balances: object = None
    positions: tuple | None = None
    orders: tuple | None = None
    orders_complete: bool = False
    message: str = ""
    quote: dict | None = None
    spot: dict | None = None
    ahead: timedelta | None = None      # see ``Page.ahead``
    before: tuple = ()          # the orders of an earlier read, when the account was read twice


async def _facts(account, order=None):
    """Read the account past every cache, and the quote of the order's instrument. A failed read leaves its part empty.

    Schwab is asked for the positions first and for the orders after that, so an order that fills in between is over in the
    one and missing in the other. For an exit ``_learn`` counts such sells. For an entry everything is read once more when a
    fill can be that new: these positions are newer than the first order list, and ``_claims`` counts what was open in
    either list."""
    facts, quotes = await asyncio.gather(_snapshot(account), _quotes(order))
    if order is not None and order["role"] == "entry" and any(_may_be_new(row, facts.begun) for row in facts.orders or ()):
        again = await _snapshot(account)
        facts = replace(again, before=facts.orders, orders_complete=facts.orders_complete and again.orders_complete)
    return replace(facts, **quotes)


def _may_be_new(row: Order, begun):
    """Whether this order can have filled after the positions were read. A fill without a time can be new."""
    if row.filled == 0 or (row.filled is None and not row.fills and _is_open(row)):
        return False
    return not row.fills or any(fill.time is None or fill.time > begun - POSITIONS_LAG for fill in row.fills)


async def _snapshot(account):
    for intent in [key for key in list(_order_ids) if _order_id(key) is None]:
        _order_ids.pop(intent, None)
    service = get_service()
    service.invalidate(account["provider"], account["fingerprint"])
    begun = service.now()
    linked = frozenset({account["fingerprint"]})
    snapshot = await service.snapshot(account["provider"], linked=linked, fresh=True)
    if snapshot.as_of < begun and snapshot.state is not State.RATE_LIMITED:
        # The reader still leaves Schwab alone after an earlier failure. An owner's order asks again, once.
        service.reset(account["provider"])
        snapshot = await service.snapshot(account["provider"], linked=linked, fresh=True)
    found = next((row for row in snapshot.accounts if row.account.fingerprint == account["fingerprint"]), None)
    if found is None:
        return Facts(begun, message=snapshot.message)

    def fresh(name):
        section = found.sections[name]
        return getattr(found, name) if section.state in CONNECTED and section.as_of >= begun else None
    balances, positions, orders = (fresh(name) for name in ("balances", "positions", "orders"))
    return Facts(begun, found.account.account_type, found.account.options_level, balances,
                 positions.rows if positions and positions.complete else None,
                 orders.rows if orders else None, bool(orders and orders.complete), snapshot.message,
                 ahead=orders.ahead if orders else None)


async def _quotes(order):
    if order is None:
        return {}
    name, (underlying, expiry) = order["instrument"], _option(order)
    try:
        found = await schwab.get_client().quotes([name] if expiry is None else [name, underlying])
    except schwab.SchwabError:
        return {}
    return dict(quote=found.get(name), spot=found.get(underlying) if expiry else None)


# ------------------------------------------------------------------------------- orders at the broker

def _legs(order: Order):
    """Every leg with its open quantity. An order whose state is unclear counts in full."""
    left = order.remaining if order.outcome == "working" and order.remaining is not None else order.quantity
    legs = order.legs or (Leg(order.symbol, order.asset_type or "unknown", order.side, left, order.underlying,
                              multiplier=order.multiplier),)
    return [replace(leg, side=(leg.side or "").upper(), underlying=leg.underlying or _fields(leg.symbol)["underlying"] or leg.symbol)
            for leg in legs]


def _units(leg: Leg):
    """How many shares or contract units one of this leg stands for. 100 for a contract that states no other number."""
    if (leg.asset_type or "").lower() != "option" and _fields(leg.symbol)["asset_type"] != "option":
        return 1
    return leg.multiplier if leg.multiplier and leg.multiplier > 0 else 100


def _claims(facts):
    """The orders that count as open. After two reads, one that was open in the first counts as it was then: the positions
    are newer than that list, so its fills are at worst counted twice and never missed."""
    first = {order.ref: order for order in facts.before if order.ref and _is_open(order)}
    return [first.pop(order.ref, order) for order in facts.orders or ()] + list(first.values())


def _fields(symbol):
    try:
        return instrument(symbol or "")
    except ValueError:
        return dict(asset_type=None, underlying=None)


def _is_open(order: Order):
    """Working, or in a state the broker's report leaves open. A report that is over needs no attention here."""
    return order.outcome == "working" or (order.outcome == "uncertain" and (order.raw_status or "").lower() not in TERMINAL)


def _held(positions, name):
    """(long, short) quantity of one instrument, or None when a stated position has no quantity."""
    rows = [row for row in positions if row.symbol == name and not row.legs]
    if any(row.long_quantity is None and row.short_quantity is None for row in rows):
        return None
    return (sum((row.long_quantity or Decimal(0) for row in rows), Decimal(0)),
            sum((row.short_quantity or Decimal(0) for row in rows), Decimal(0)))


def _roles(orders, positions, ledger):
    """{id(order): role} of a list of orders: ``entry``, ``exit`` or ``unclear``. The ledger knows our own. For the others
    it is the direction against the positions: a sell of more than is held opens a short position, so it is an entry, and so
    is a buy of more than is short. Open orders count together, those of one OCO group once. Our own exits come first and
    protective stops next, so that what goes beyond the holding is never the protection."""
    roles, claims = {}, {}          # claims: (symbol, buy) -> {order or OCO group: units that open exits take}

    def rank(order):
        return (not _is_open(order), order.ref not in ledger, "STOP" not in (order.order_type or "").upper(),
                stamp(order.entered_at or _now()), order.ref or "")
    for order in sorted(orders, key=rank):
        kinds, legs, group = set(), _legs(order), order.group or id(order)
        for leg in legs:
            if order.ref in ledger:
                kinds.add(ledger[order.ref]["role"])
            elif leg.side in ("SELL_TO_CLOSE", "BUY_TO_CLOSE", "BUY_TO_COVER"):
                kinds.add("exit")
            elif leg.side in ("BUY", "SELL"):
                long, short = _held(positions or (), leg.symbol) or (None, None)
                held = short if leg.side == "BUY" else long
                others = sum(units for key, units in claims.get((leg.symbol, leg.side == "BUY"), {}).items() if key != group)
                kinds.add("unclear" if positions is None or held is None else "entry" if not held
                          else "unclear" if leg.quantity is None else "entry" if leg.quantity + others > held else "exit")
            else:
                kinds.add("entry" if leg.side in BUYS | SELLS else "unclear")
        role = roles[id(order)] = "entry" if "entry" in kinds else "unclear" if "unclear" in kinds else "exit"
        for leg in legs if role == "exit" and _is_open(order) else ():
            taken = claims.setdefault((leg.symbol, leg.side in BUYS), {})
            taken[group] = max(taken.get(group, Decimal(0)), leg.quantity or Decimal(0))
    return roles


def _sells(order: Order):
    """The legs that sell something an exit could sell too: a stock, an option, or what Schwab does not say."""
    return [leg for leg in _legs(order) if leg.side not in BUYS
            and (leg.symbol is not None or (leg.asset_type or "").lower() not in OTHER_ASSETS)]


def _working_sells(orders, name):
    """Units of a holding that open sell orders already claim, or None when one does not say how many, or of what."""
    total = Decimal(0)
    for order in orders:
        if not _is_open(order):
            continue
        for leg in _sells(order):
            if leg.symbol in (None, name):
                if leg.symbol is None or leg.quantity is None or leg.quantity < 0:
                    return None
                total += leg.quantity
    return total


def _hidden(ledger, facts):
    """Orders of ours that no open order at Schwab stands for keep their whole reservation: those it does not list, and those
    that are over without a clear report of what was filled."""
    seen = {order.ref: order for order in _claims(facts) if order.ref}
    return [row for row in ledger if row["broker_ref"] not in seen
            or (row["state"] == "unknown" and not _is_open(seen[row["broker_ref"]]))]


# ------------------------------------------------------------------------------- what the positions may not show yet
#
# Schwab's positions follow its order list with a delay that nobody states. A sell in the order list is therefore counted
# until it is in the positions for certain. That is so in two cases:
#   - its fill is older than ``POSITIONS_LAG`` (a fill without a usable time is dated by the close of its order, the end of
#     the day it was good for, or the moment this process first saw it), or
#   - the holding has shrunk as far as the sells explain: ``before`` is a holding that was certain, with every sell known
#     then added back, so ``before`` minus all sells known now is still there, whatever the positions show.
# A buy never counts before the positions show it, so it can only make the wait longer. Adding the buys in the order list to
# ``before`` would end that wait, but the positions can have a buy before that list does: it would count twice, and free
# shares that are gone. Nothing of this is saved: after a restart only the first case is left, which waits for the bound.
#
# The bound needs a clock that can be trusted. When the wall clock moved against the monotonic one since an earlier read, or
# differs from Schwab's, every known sell counts as just made. Linux stops the monotonic clock while the machine sleeps, so
# waking up looks like such a step too.

@dataclass
class _Sales:
    """The sells of one instrument that this process has seen."""
    parts: dict = field(default_factory=dict)       # order -> [(units, when they were sold at the latest)]
    before: Decimal | None = None

    def total(self):
        return sum((units for parts in self.parts.values() for units, _ in parts), Decimal(0))

    def recent(self, begun):
        """What positions whose read began at this moment may be without."""
        return [(units, at) for parts in self.parts.values() for units, at in parts if at > begun - POSITIONS_LAG]


def _sold_units(order: Order, leg: Leg, own):
    """How much of its instrument this sell leg has sold, at most. What is still open is claimed by ``_working_sells``, and
    what is unclear about an order of ours by its reservation."""
    filled, row = order.filled, own.get(order.ref)
    if filled is None and _is_open(order):
        filled = order.quantity - leg.quantity if not order.legs and None not in (order.quantity, leg.quantity) else Decimal(0)
    elif filled is None:
        filled = Decimal(0) if row else EVERYTHING if order.quantity is None else order.quantity
    if row:
        filled = max(filled, Decimal(row["filled_quantity"] or 0))
    if filled <= 0 or not order.legs:
        return max(filled, Decimal(0))
    return filled * leg.quantity / order.quantity if order.quantity and leg.quantity else EVERYTHING


def _session_close(moment):
    """The end of the regular session that a day order entered at this moment works in."""
    day = moment.astimezone(EASTERN).date()
    for ahead in range(10):
        bounds = session_bounds(day + timedelta(days=ahead))
        if bounds and moment < bounds[1]:
            return bounds[1]
    return None


def _dated(order: Order, name, known, total, now, looked):
    """[(units, when they were sold at the latest)] for what an order sold beyond ``known``. No time is later than now, or
    earlier than the last complete read, which did not have these units."""
    fills = [(fill.quantity, fill.time) for fill in order.fills if fill.symbol in (None, name)]
    latest = now
    if fills and all(None not in fill for fill in fills) and sum(units for units, _ in fills) == total:
        latest = max(at for _, at in fills)
    elif not _is_open(order) and order.closed_at:
        fills, latest = [], order.closed_at
    elif (order.duration or "").upper() == "DAY" and order.entered_at and (close := _session_close(order.entered_at)):
        fills, latest = [], close + EXTENDED_HOURS
    else:
        fills = []
    parts = fills if fills and not known else [(total - known, latest)]
    return [(units, min(now, max(at, looked or at))) for units, at in parts]


def _clock_problem(facts):
    """Why the times Schwab states mean nothing here, or None."""
    if facts.ahead is None or abs(facts.ahead) <= CLOCK_SLACK:
        return None
    return (f"This computer's clock is {round(abs(facts.ahead).total_seconds())} seconds "
            f"{'ahead of' if facts.ahead > timedelta(0) else 'behind'} Schwab's, so it is not certain what was sold a moment ago. "
            "Correct the clock, or sell at Schwab.")


def _learn(account, facts, own):
    """Take in one read of an account: what its orders have sold, and what is certain of each holding. Reads can arrive in
    any order. ``own`` are our orders in this list by their reference."""
    if facts.orders is None:
        return
    sold = {}
    for order in facts.orders:
        for leg in _sells(order):
            if units := _sold_units(order, leg, own):
                key = leg.symbol, order.ref or (order.entered_at, order.quantity, order.limit_price, order.stop_price)
                sold[key] = sold.get(key, (0,))[0] + units, order
    with _sales_lock:
        now = _now()
        begun, clock = min(facts.begun, now), timedelta(seconds=now.timestamp() - monotonic())
        sales, (looked, reference) = _sales.setdefault(account, {}), _looked.get(account, (None, clock))
        for (name, key), (units, order) in sold.items():
            parts = sales.setdefault(name, _Sales()).parts.setdefault(key, [])
            if units > (known := sum((units for units, _ in parts), Decimal(0))):
                parts += _dated(order, name, known, units, now, looked)
        if abs(clock - reference) > CLOCK_SLACK or _clock_problem(facts):
            looked, reference = now, clock
            for item in sales.values():
                item.parts = {key: [(units, now) for units, _ in parts] for key, parts in item.parts.items()}
        if facts.orders_complete:
            looked = max(begun, looked or begun)
        _looked[account] = looked, reference
        if not facts.orders_complete or facts.positions is None:
            return
        for name in {*sales, *(row.symbol for row in facts.positions)} - {None}:
            if (held := _held(facts.positions, name)) is None:
                continue
            item = sales.setdefault(name, _Sales())
            with_sales = held[0] + item.total()
            certain = with_sales - sum(units for units, _ in item.recent(begun))
            # A holding that is smaller than the known sells explain lost shares in another way: that is the new ``before``.
            item.before = certain if item.before is None else max(min(item.before, with_sales), certain)


def _certain(facts, account, name, long, now):
    """(how much of a shown holding is there for certain, how many seconds until the rest is)."""
    begun = min(facts.begun, now)
    with _sales_lock:
        sales = _sales.get(account, {})
        item, nameless = sales.get(name), sales.get(None)
        certain = Decimal(0) if item is None or item.before is None else max(min(long, item.before - item.total()), Decimal(0))
        recent = nameless.recent(begun) if nameless else []       # a sell that does not say of what
        if recent:
            certain = Decimal(0)
        recent += item.recent(begun) if item else []
    wait = max((at for _, at in recent), default=now - POSITIONS_LAG) + POSITIONS_LAG - now
    return certain, max(math.ceil(wait.total_seconds()), 1)


def _free_to_sell(facts, account, name, hidden, now):
    """Whole units of a holding that an exit may sell: what is there for certain, minus what open sell orders claim, minus
    our own orders Schwab does not show. None when Schwab does not state enough to know, or our clock is off."""
    if facts.positions is None or facts.orders is None or not facts.orders_complete or _clock_problem(facts):
        return None
    held, claimed = _held(facts.positions, name), _working_sells(_claims(facts), name)
    if held is None or claimed is None:
        return None
    long, short = held
    if short:
        return Decimal(0)
    waiting = sum(row["reserved_quantity"] for row in hidden if row["instrument"] == name)
    certain = _certain(facts, account, name, long, now)[0].to_integral_value(rounding=ROUND_FLOOR)
    return max((certain - claimed - waiting).to_integral_value(rounding=ROUND_FLOOR), Decimal(0))


def _wait_text(units, seconds):
    return (f"{_text(units)} were sold a moment ago or may have been, and Schwab's positions may not show it yet. Try again "
            f"in {seconds} second{'s' * (seconds != 1)}, or sell at Schwab.")


# ------------------------------------------------------------------------------- gates

def _regular_hours(now):
    bounds = session_bounds(now.astimezone(EASTERN).date())
    return bool(bounds and bounds[0] <= now < bounds[1])


def close_before(day):
    """When the owner must have closed a contract that expires on this day: 15:30 ET, or 30 minutes before an early close."""
    regular, bounds = datetime.combine(day, CLOSE_BEFORE, EASTERN), session_bounds(day)
    return min(regular, (bounds[1] - EARLY_CLOSE_LEAD).astimezone(EASTERN)) if bounds else regular


class _Review:
    def __init__(self):
        self.gates, self.warnings, self.price, self.value, self.fees = [], [], None, None, Decimal(0)

    def gate(self, code, passed, good, bad):
        self.gates.append(dict(code=code, ok=bool(passed), message=good if passed else bad))
        return passed

    @property
    def failed(self):
        return [gate["message"] for gate in self.gates if not gate["ok"]]


def _price(review, order, facts, now):
    """The price the estimate uses, and whether the entered one makes sense against the market."""
    entry, quote = order["role"] == "entry", facts.quote or {}
    aged = risk.check_quote_age(quote, now)[0] if quote else ["no quote"]
    bid, ask = (risk._dec(quote.get(name)) if not aged else None for name in ("bid", "ask"))
    bid, ask = bid if bid and bid > 0 else None, ask if ask and ask > 0 else None
    limit, stop = (order[name] and Decimal(order[name]) for name in ("limit_price", "stop_price"))
    review.price = limit or stop or (ask if entry else bid)
    problem = None
    if entry and limit and ask and limit > ask * Decimal("1.1") and limit - ask > Decimal("0.10"):
        problem = "The limit price is far above the ask."
    elif not entry and stop and bid and stop >= bid:
        problem = "The stop price must be below the current bid, or it triggers at once."
    elif not entry and order["order_type"] == "limit" and bid and limit < bid / 2:
        problem = "The limit price is less than half of the bid."
    review.gate("price", problem is None, "The price fits the market.", problem)
    if not entry and bid is None:
        review.warnings.append("No current bid is available, so the price was not compared with the market.")


def _typed(order, review, equity):
    """The words the owner types for a large order, or for one whose size is not known."""
    if (review.value is not None and equity is not None and equity > 0 and review.value <= TYPED_NOTIONAL
            and review.value <= equity * TYPED_EQUITY_PCT / 100):
        return None
    return _describe(order)


def _untradable(account):
    """Why this account can never be activated as it stands, or None. The database refuses the activation too."""
    if account["execution"] == "locked":
        return None
    if account["account_class"] != "taxable":
        return "Retirement accounts are read-only here. Only an account you marked as taxable can trade."
    return "Schwab has not reported this as a cash or margin account. Refresh the account first."


def _evaluate(db, account, order, facts, now, *, own=None):
    """Every check of one order against fresh facts and the ledger. ``own`` is the order's intent, once it has one."""
    review = _Review()
    ledger = [row for row in _open_rows(db, account["id"]) if row["id"] != own]
    hidden = _hidden(ledger, facts)
    review.gate("fresh_account", facts.positions is not None and facts.orders is not None,
                "Positions and orders were read just now.",
                f"Schwab's positions and orders could not be read just now. {facts.message}".strip())
    if order["order_type"] == "market":
        review.gate("market_hours", _regular_hours(now), "The market is open.",
                    "Market orders are available during regular hours only.")
    _price(review, order, facts, now)
    if review.price is not None:
        review.value = review.price * order["quantity"] * _multiplier(order)
    review.fees = OPTION_FEE_PER_CONTRACT * order["quantity"] if order["asset_type"] == "option" else STOCK_COMMISSION
    if order["role"] == "exit":
        _exit_gates(review, account, order, facts, hidden, now)
    else:
        _entry_gates(review, db, account, order, facts, now, ledger, hidden)
    return review


def _exit_gates(review, account, order, facts, hidden, now):
    """An exit only has to sell what is held and free: no switch, limit or balance may keep a position open."""
    name = order["instrument"]
    if facts.positions is not None and facts.orders is not None:
        long, short = _held(facts.positions, name) or (Decimal(0), Decimal(0))
        free = _free_to_sell(facts, account["id"], name, hidden, now)
        certain, seconds = _certain(facts, account["id"], name, long, now)
        if not facts.orders_complete:
            review.gate("held", False, "", f"Schwab listed only a part of the orders, so it is not certain how much of {name} is "
                                           "free to sell. Sell it at Schwab.")
        elif problem := _clock_problem(facts):
            review.gate("held", False, "", problem)
        elif free is None:
            review.gate("held", False, "", f"Schwab does not say how much of {name} is free to sell: a holding or an open order "
                                           "there has no quantity or no symbol. Sell it at Schwab.")
        elif not long or short:
            review.gate("held", False, "", f"This account holds no {name} to sell. Short selling and writing options are "
                                           "not available.")
        else:
            why = "" if certain < long and free == int(certain) else " Other sell orders or an unsettled order claim the rest."
            why += f" {_wait_text(long - certain, seconds)}" if certain < long else ""
            review.gate("held", order["quantity"] <= free, f"{_text(free)} of {_text(long)} are free to sell.",
                        f"Only {_text(free)} of {_text(long)} are free to sell.{why}")
    if order["order_type"] == "stop":
        review.warnings.append("A stop sells at the market price once it triggers, which can be below the stop price.")
    if order["order_type"] == "stop_limit":
        review.warnings.append("A stop limit may not sell at all when the price falls through the limit.")


def _entry_gates(review, db, account, order, facts, now, ledger, hidden):
    gate, name, (underlying, expiry) = review.gate, order["instrument"], _option(order)
    limits, balances, cost = _limits(db, account["id"]), facts.balances, None
    if review.value is not None:
        cost = review.value + review.fees
    gate("account_type", account["execution"] == "locked" and facts.account_type in ("cash", "margin"),
         "This is a taxable cash or margin account.", _untradable(account) or "Schwab does not report this as a cash or margin "
                                                                              "account.")
    unknown = [row for row in ledger if row["state"] == "unknown" and row["role"] == "entry"]
    gate("unknown_orders", not unknown, "No earlier order is unresolved.",
         "An earlier buy order has an unknown outcome. Resolve it first.")
    gate("limits", limits is not None, "Limits are set.", "Set this account's limits first.")
    if limits and cost is not None:
        most = Decimal(limits["max_order_notional"])
        gate("order_size", review.value <= most, f"Within ${_money(most)} per order.", f"Above the limit of ${_money(most)} per order.")
        if order["order_type"] == "market":
            most = Decimal(limits["max_market_notional"])
            gate("market_size", review.value <= most, f"Within ${_money(most)} per market order.",
                 f"Above the limit of ${_money(most)} per market order.")
    gate("regular_hours", _regular_hours(now), "The market is open.", "Buy orders are available during regular hours only.")
    _quote_gates(review, order, facts, now)
    if expiry:
        gate("options", bool(limits and limits["options_allowed"]) and _options_approved(facts.options_level),
             "Options are allowed.", "Options are switched off in this account's limits, or Schwab has not approved them.")
        if facts.options_level is None:
            review.warnings.append("Schwab does not say here whether this account may trade options. It refuses the order if not.")
        today = now.astimezone(EASTERN).date()
        cutoff = close_before(expiry)
        problems = [reject.message for reject in risk.expiry_gate(expiry, now)]
        if expiry == today and now >= cutoff:
            problems = [f"No new contracts that expire today at or after {cutoff:%H:%M} ET."]
        gate("expiry", not problems, "The contract has not expired.", " ".join(problems))
        if expiry == today:
            review.warnings.append(f"This contract expires today. Nothing closes it for you: close it before {cutoff:%H:%M} ET.")
    _money_gates(review, order, facts, limits, hidden, underlying, cost)


def _options_approved(level):
    """False when the broker states that there is no approval. Not stated is not a refusal: the review says so."""
    return level is None or str(level).strip().lower() not in ("0", "none", "")


def _quote_gates(review, order, facts, now):
    """Tier 1's own quote rules, with the swing caps for an order the owner enters: a spread in proportion to the price
    for a stock, and the limits of contracts that do not expire today for an option."""
    if facts.quote is None:
        review.gate("quote", False, "", "No current quote is available.")
        return
    expiry = _option(order)[1]
    limits = (risk.stock_limits_for("swing") if expiry is None else risk.ZERO_DTE_LIMITS if risk.is_zero_dte(expiry, now)
              else risk.OPTION_LIMITS)
    result = risk.entry_gates(facts.quote, now=now, spot_time_ms=(facts.spot or {}).get("quote_time_ms"), limits=limits)
    review.gate("quote", result.ok, "The quote is fresh and its market is tight enough.",
                " ".join(reason.message for reason in result.reasons))


def _day_pnl(facts):
    """Today's result, the worse of two readings: the change in equity since the start of the day (a deposit can hide a
    loss in it) and the open positions' own result today. None when Schwab does not state the first one."""
    balances = facts.balances
    if balances is None or None in (balances.equity, balances.start_equity):
        return None
    change = balances.equity - balances.start_equity
    results = [row.day_pnl for row in facts.positions or ()]
    return change if not results or None in results else min(change, sum(results))


def _exposure(facts, hidden):
    """{underlying: dollars} of all positions and open buy orders, or None when one of them has no usable value: a price or a
    quantity of zero or less (a credit) must never lower what the others add up to, and the price of an order with several
    legs does not say what it risks."""
    totals = {}

    def add(key, value):
        totals[key] = totals.get(key, Decimal(0)) + value
    for row in facts.positions or ():
        if row.market_value is None:
            return None
        add(row.underlying or row.symbol, abs(row.market_value))
    for order in _claims(facts):
        if not _is_open(order):
            continue
        if order.legs:
            return None
        for leg in _legs(order):
            if leg.side in SELLS - {"SELL_SHORT", "SELL_TO_OPEN", "SELL_SHORT_EXEMPT"}:
                continue
            price = order.stop_price if order.limit_price is None else order.limit_price
            if leg.quantity is None or leg.quantity <= 0 or price is None or price <= 0:
                return None
            add(leg.underlying, leg.quantity * price * _units(leg))
    for row in hidden:
        if row["role"] == "entry":
            add(_stated_underlying(facts, _option(row)[0]), Decimal(row["reserved_amount"]))
    return totals


def _stated_underlying(facts, root):
    """What Schwab calls the underlying of contracts with this root, where a position or an order says so: the weekly
    contracts of an index have a root of their own."""
    rows = [*(facts.positions or ()), *(leg for order in _claims(facts) for leg in _legs(order))]
    return next((row.underlying for row in rows if row.underlying and _fields(row.symbol)["underlying"] == root), root)


def _money_gates(review, order, facts, limits, hidden, underlying, cost):
    gate, balances = review.gate, facts.balances
    equity = balances.equity if balances else None
    if not gate("fresh_balances", balances is not None and equity is not None and equity > 0 and cost is not None,
                "Balances were read just now.", "Schwab's balances or the price of this order could not be read just now."):
        return
    gate("restrictions", balances.closing_only is not True and balances.in_call is not True, "No restriction is reported.",
         "Schwab restricts this account to closing orders, or it has an open call.")
    if None in (balances.closing_only, balances.in_call):
        review.warnings.append("Schwab does not state every account restriction here.")
    reserved = sum((Decimal(row["reserved_amount"]) for row in hidden if row["role"] == "entry"), Decimal(0))
    power = balances.buying_power
    if order["asset_type"] == "option" and facts.account_type != "cash":
        power = balances.option_buying_power
    gate("buying_power", power is not None and cost + reserved <= power, "Buying power covers the order.",
         "Buying power is not stated." if power is None else "Buying power does not cover the order.")
    if facts.account_type != "margin":
        settled = balances.settled_cash
        gate("settled_cash", settled is not None and cost + reserved <= settled, "Settled cash covers the order.",
             "Settled cash cannot be read for this cash account, so buying is blocked." if settled is None
             else "Settled cash does not cover the order.")
    exposure = _exposure(facts, hidden) if facts.positions is not None and facts.orders is not None else None
    if gate("exposure_known", exposure is not None, "Positions and open buy orders have values.",
            "A position or an open buy order has no value, or an open order has several legs, so exposure cannot be checked."
            ) and limits:
        most = Decimal(limits["max_position_pct"])
        gate("position_size", exposure.get(_stated_underlying(facts, underlying), Decimal(0)) + review.value <= equity * most / 100,
             f"{underlying} stays within {most}% of equity.", f"{underlying} would exceed {most}% of equity.")
        gate("portfolio_exposure", sum(exposure.values()) + review.value <= equity * MAX_EXPOSURE_PCT / 100,
             "Everything together stays within equity.", "All positions together would exceed the account's equity.")
    if limits and facts.orders is not None:
        count = sum(map(_is_open, _claims(facts))) + len(hidden)
        gate("open_orders", facts.orders_complete and count < limits["max_open_orders"],
             f"{count} of {limits['max_open_orders']} open orders are in use.",
             f"{count} orders are open. The limit is {limits['max_open_orders']}." if facts.orders_complete
             else "Schwab listed only a part of the orders.")
    if limits:
        pnl, most = _day_pnl(facts), Decimal(limits["daily_loss_pct"])
        gate("daily_loss", pnl is not None and pnl > -(balances.start_equity or 0) * most / 100,
             f"Today's result is above the loss limit of {most}%.",
             "Today's profit or loss cannot be computed, so buying is blocked." if pnl is None
             else f"Today's loss has reached the limit of {most}%.")


# ------------------------------------------------------------------------------- prepare

def _payload_hash(account, order):
    """Of the broker's order and where it goes. The confirmation has to repeat it."""
    text = json.dumps([account["id"], account["generation"], _schwab_orders.order_json(order)], sort_keys=True)
    return sha256(text.encode()).hexdigest()


def _save_intent(db, profile, session, account, order, review, typed, now, batch=None):
    entry, moment = order["role"] == "entry", stamp(now)
    row = dict(id=uuid4().hex, profile=profile, account=account["id"], generation=account["generation"], session=session,
               batch=batch, **order, payload_hash=_payload_hash(account, order), idempotency_key=uuid4().hex,
               reserved_amount=_text(review.value * (MARKET_CUSHION if order["order_type"] == "market" else 1) + review.fees)
               if entry else "0",
               reserved_quantity=0 if entry else order["quantity"], typed_text=typed,
               consent_expires_at=stamp(now + timedelta(seconds=CONSENT_SECONDS)), created_at=moment, updated_at=moment)
    db.execute(f"INSERT INTO live_order_intents ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    _event(db, row["id"], None, "prepared", "Prepared for the owner's confirmation.")
    return row


async def prepare(path, profile, session, account, order):
    """The review of a ticket. Only an order that passes every check gets an id to confirm, and it replaces any other
    unconfirmed order of the account, so a changed ticket leaves no consent behind."""
    row = await asyncio.to_thread(_load, path, profile, account)
    facts = await _facts(row, order)
    await asyncio.to_thread(_sync, path, row, facts)

    def check():
        with _reading(path) as db:
            closed = [lock for lock in _locks(path, db, row, order["role"]) if not lock["open"]]
            return _evaluate(db, row, order, facts, _now()), closed
    review, closed = await asyncio.to_thread(check)
    notice = None
    if review.failed:
        pass
    elif closed:
        notice = "Only local checks ran. Schwab's own preview is not available while live execution is locked."
    else:
        notice = await _preview(row, order, review)

    def save():
        with transaction(path) as db:
            _void(db, "account=?", (account,), "The ticket changed.")
            if review.failed:
                return None, None
            again = _account(db, profile, account)
            if again["generation"] != row["generation"]:
                raise HTTPException(409, "The brokerage was connected again. Prepare the order again.")
            typed = _typed(order, review, facts.balances.equity if facts.balances else None)
            return _save_intent(db, profile, session, row, order, review, typed, _now()), typed
    intent, typed = await asyncio.to_thread(save)
    sign = 1 if order["role"] == "entry" else -1
    return dict(
        intent=intent and intent["id"], consent=intent and intent["payload_hash"], can_confirm=intent is not None,
        expires_at=intent and intent["consent_expires_at"], confirm_text=typed, order=order, description=_describe(order),
        gates=review.gates, warnings=review.warnings, notice=notice, locks=closed,
        estimate=dict(price=_text(review.price, 4), value=_money(review.value), fees=_money(review.fees),
                      total=_money(None if review.value is None else review.value + sign * review.fees),
                      note="Exchange and regulatory fees are not included."))


async def _preview(account, order, review):
    """Schwab's own opinion, when it gives one. Its rejections stop an entry and only warn about an exit."""
    try:
        receipt = await _transport(account).preview(account["fingerprint"], _schwab_orders.order_json(order))
    except Exception as error:      # a preview is never needed: the local checks decide
        log.warning("The Schwab preview failed (%s).", type(error).__name__)
        receipt = None
    if receipt is None or receipt.outcome != "accepted" or receipt.body is None:
        return "Schwab's preview is unavailable. Only local checks ran."
    rejects, warnings = _schwab_orders.preview_messages(receipt.body)
    if order["role"] == "entry":
        review.gate("schwab_preview", not rejects, "Schwab's preview has no objection.", "Schwab: " + " ".join(rejects))
    else:
        warnings = rejects + warnings
    review.warnings += [f"Schwab: {message}" for message in warnings]
    return None


def _transport(account):
    return _TRANSPORTS[account["provider"]](get_service().identities)


# ------------------------------------------------------------------------------- confirm and send

def _claim(path, profile, session, intent, consent, typed, facts, *, batch=False):
    """Admit one order: every lock, the consent and all checks again, with the reservation, in one short transaction that
    a kill switch either precedes or follows. Returns (account, intent row, whether this call claimed it)."""
    now, lapsed = _now(), None
    with transaction(path) as db:
        row = _intent(db, profile, intent)
        account = _account(db, profile, row["account"])
        if row["state"] != "prepared":
            return account, row, False          # confirmed before, or void: its saved status is the answer
        _require_locks(path, db, account, row["role"])
        _check_consent(row, session, consent, typed, batch)
        deadline = datetime.fromisoformat(row["consent_expires_at"]) + timedelta(seconds=LIQUIDATE_SECONDS if batch else 0)
        if now >= deadline:
            lapsed = "The confirmation expired."
        elif row["generation"] != account["generation"]:
            lapsed = "The brokerage was connected again."
        elif row["payload_hash"] != _payload_hash(account, row):
            lapsed = "The order does not match what was reviewed."
        if lapsed:
            _move(db, row, "void", lapsed)
        else:
            _settle_orphans(db, account["id"])
            if _unfinished(db, "dispatching", "account=?", (account["id"],)):
                raise HTTPException(409, "Another order of this account is being sent. Wait for its answer.")
            if _ended_unseen(db, account["id"], facts):
                raise HTTPException(409, "Another order of this account has just ended. Confirm again.")
            review = _evaluate(db, account, row, facts, now, own=row["id"])
            if review.failed:
                raise HTTPException(409, dict(message="The order no longer passes every check. " + " ".join(review.failed),
                                              gates=review.gates))
            equity = facts.balances.equity if facts.balances else None
            grown = row["role"] == "entry" and review.value + review.fees > Decimal(row["reserved_amount"])
            if not batch and (grown or (row["typed_text"] is None and _typed(row, review, equity))):
                lapsed = "The order's value changed since the review."
                _move(db, row, "void", lapsed)
            else:
                _move(db, row, "dispatching", "Confirmed by the owner.", dispatched_at=stamp(now),
                      confirmed_at=row["confirmed_at"] or stamp(now))
                row = _intent(db, profile, intent)
    if lapsed:
        raise HTTPException(409, f"{lapsed} Prepare the order again.")
    return account, row, True


def _ended_unseen(db, account, facts):
    """Whether an order ended after these facts were read and is not in them: neither the positions nor the open orders
    count it. Only a just-sent order can be missing, so the search stays within the last minutes."""
    seen = {order.ref for order in facts.orders or ()}
    rows = db.execute("""SELECT broker_ref FROM live_order_intents WHERE account=? AND created_at>=? AND updated_at>?
                         AND broker_ref IS NOT NULL AND released_at IS NOT NULL""",
                      (account, stamp(facts.begun - RECENTLY_SENT), stamp(facts.begun)))
    return any(row["broker_ref"] not in seen for row in rows)


def _check_consent(row, session, consent, typed, batch=False):
    if row["session"] != session:
        raise HTTPException(409, "This order was prepared in another session. Prepare it again.")
    if batch:       # the whole liquidation was typed and confirmed at once
        if row["confirmed_at"] is None:
            raise HTTPException(409, "This liquidation was not confirmed.")
        return
    if row["batch"]:
        raise HTTPException(409, "This order belongs to a liquidation. Confirm that instead.")
    if consent != row["payload_hash"]:
        raise HTTPException(409, "This is not the order that was reviewed. Prepare it again.")
    if row["typed_text"] and _words(typed) != row["typed_text"]:
        raise HTTPException(422, f"Type {row['typed_text']} to confirm this order.")


def _words(text):
    return " ".join((text or "").upper().split())


async def confirm(path, profile, session, intent, consent, typed):
    """Send one reviewed order, once. Confirming it again returns its saved status."""
    def look():
        with _reading(path) as db:
            row, account = _intent(db, profile, intent), None
            if row["state"] == "prepared":
                account = _account(db, profile, row["account"])
                _require_locks(path, db, account, row["role"])
                _check_consent(row, session, consent, typed)
            return account, row
    account, row = await asyncio.to_thread(look)
    if row["state"] == "prepared":
        await _admit(path, profile, session, account, row, consent, typed)
    return await asyncio.to_thread(_status_of, path, profile, intent)


def _status_of(path, profile, intent):
    with _reading(path) as db:
        return _shown(db, _intent(db, profile, intent))


async def _admit(path, profile, session, account, row, consent=None, typed=None, *, batch=False):
    """Claim an order against fresh facts and send it. From before the claim until its answer is saved the order counts as
    being sent, and it runs to that end even when the request that asked for it goes away."""
    facts = await _facts(account, row)
    await asyncio.to_thread(_sync, path, account, facts)

    async def run():
        _sending[row["id"]] += 1
        try:
            claim = await asyncio.to_thread(_claim, path, profile, session, row["id"], consent, typed, facts, batch=batch)
            if claim[2]:
                await _send(path, *claim[:2])
        finally:
            _sending[row["id"]] -= 1
            if not _sending[row["id"]]:
                del _sending[row["id"]]
    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    await asyncio.shield(task)


async def _send(path, account, row):
    service, ref = get_service(), None
    try:
        receipt = await _transport(account).place(account["fingerprint"], _schwab_orders.order_json(row))
    except Exception as error:      # it may have left before this: never "not sent"
        receipt = _schwab_orders.Receipt("unknown", f"Sending failed ({type(error).__name__}).")
    if receipt.order_id:
        _remember_id(row["id"], receipt.order_id)
    outcome, reason = receipt.outcome, receipt.message
    if receipt.correl_id:
        reason += f" Correlation id {receipt.correl_id}."
    if outcome == "accepted":
        try:
            ref = service.identities.order_ref(account["provider"], receipt.order_id)
        except IdentityError as error:
            outcome, reason = "unknown", str(error)
    state = {"accepted": "accepted", "refused": "rejected", "unsent": "rejected"}.get(outcome, "unknown")
    status = None if receipt.status is None else str(receipt.status)

    def record():
        with transaction(path) as db:
            now = db.execute("SELECT * FROM live_order_intents WHERE id=?", (row["id"],)).fetchone()
            if now["state"] in ("dispatching", "unknown") and now["broker_ref"] is None:
                _move(db, now, state, reason, status, **({"broker_ref": ref} if ref else {}))

    def killed():
        with _reading(path) as db:
            return _kill_reason(db) is not None
    for wait in (*RECORD_WAITS, None):
        try:
            await asyncio.to_thread(record)
            break
        except Exception as error:      # the row stays ``dispatching``; the next read or claim makes it ``unknown``
            log.error("Schwab's answer to an order could not be saved (%s, correlation id %s).", type(error).__name__,
                      receipt.correl_id or "missing")
            if wait is not None:
                await asyncio.sleep(wait)
    service.invalidate(account["provider"], account["fingerprint"])
    try:
        if row["role"] == "entry" and receipt.order_id and await asyncio.to_thread(killed):
            await _cancel_sent(path, account, row, receipt.order_id)
    except Exception as error:          # the order's own outcome is recorded; the owner sees it as open
        log.error("An entry sent during a kill could not be cancelled (%s).", type(error).__name__)


def _remember_id(intent, order_id):
    """Schwab's own id of an order it just took, so that it can be cancelled before Schwab lists it. Never saved or logged."""
    _order_ids[intent] = order_id, _now()


def _order_id(intent):
    order_id, at = _order_ids.get(intent, (None, None))
    return order_id if order_id and _now() - at < MATCH_WINDOW else None


async def _cancel_sent(path, account, row, order_id):
    """The kill switch was pulled while this entry was on its way. Schwab may not list it yet, so it is cancelled by the id
    in Schwab's own answer and followed until the list says that it ended."""
    try:
        await asyncio.to_thread(_cancel_allowed, path, account)
        receipt = await _transport(account).cancel(account["fingerprint"], order_id)
        await asyncio.to_thread(_note_cancel, path, row["id"], receipt)
        for attempt in range(FOLLOW_READS):
            if attempt:
                await asyncio.sleep(FOLLOW_SECONDS)
            await _read(path, account, patient=False)
            if (await asyncio.to_thread(_status_of, path, row["profile"], row["id"]))["state"] in FINAL:
                return
    finally:
        def warn():
            with transaction(path) as db:
                state = db.execute("SELECT state FROM live_order_intents WHERE id=?", (row["id"],)).fetchone()["state"]
                if state not in FINAL:
                    _event(db, row["id"], state, state, "The kill switch is on, but Schwab has not confirmed that this order was "
                                                        "cancelled. Cancel it at Schwab.")
        await asyncio.to_thread(warn)


# ------------------------------------------------------------------------------- what the broker says about our orders

def _outcome(row, order: Order):
    """(state, filled quantity, reason) of the broker's report about one of our orders."""
    status, filled, before = (order.raw_status or "").lower(), order.filled, Decimal(row["filled_quantity"] or 0)
    if filled is not None and filled < before:
        return "unknown", None, "Schwab now reports less as filled than before."
    if order.outcome == "working":
        return "partial" if filled or before else "working", filled, "Schwab reports the order as open."
    if order.outcome != "known" or filled is None:
        return "unknown", None, "Schwab's report does not say for certain what was filled."
    if status == "filled":
        return "filled", filled, "Schwab filled the order."
    if status == "rejected" and not filled:
        return "rejected", filled, "Schwab rejected the order."
    if status == "expired":
        return "expired", filled, "The order expired."
    return "cancelled", filled, ("The order was replaced at Schwab. Its replacement is listed as another order."
                                 if status == "replaced" else "The order ended at Schwab.")


def _settle(db, row, order: Order, reason=None, **values):
    state, filled, told = _outcome(row, order)
    if filled is not None:
        values["filled_quantity"] = _text(filled)
        if order.average_fill_price is not None:
            values["average_price"] = _text(order.average_fill_price)
    if state != row["state"] or any(row[name] != value for name, value in values.items()):
        _move(db, row, state, " ".join(filter(None, (reason, told))), order.raw_status, **values)


def _matches(row, order: Order):
    """Whether an order at Schwab can be this one, whose answer was lost: the same order, entered around its dispatch."""
    wanted = _schwab_orders.order_json(row)
    sent = datetime.fromisoformat(row["dispatched_at"])
    return (order.ref is not None and not order.legs and order.symbol == row["instrument"]
            and (order.side or "").upper() == wanted["orderLegCollection"][0]["instruction"]
            and (order.asset_type or "").lower() == row["asset_type"]
            and (order.order_type or "").upper() == wanted["orderType"] and order.quantity == row["quantity"]
            and order.limit_price == (row["limit_price"] and Decimal(row["limit_price"]))
            and order.stop_price == (row["stop_price"] and Decimal(row["stop_price"]))
            and (order.duration or "").upper() == wanted["duration"]
            and order.entered_at is not None and abs(order.entered_at - sent) <= MATCH_WINDOW)


def _bound(db, orders):
    """The refs among these orders that already belong to an intent."""
    refs, found = [order.ref for order in orders if order.ref], {}
    for start in range(0, len(refs), 500):
        part = refs[start:start + 500]
        for row in db.execute(f"SELECT * FROM live_order_intents WHERE broker_ref IN ({','.join('?' * len(part))})", part):
            found[row["broker_ref"]] = row
    return found


def _candidates(db, account, orders):
    """{intent id: the unbound orders that can be it} for every order whose answer was lost."""
    lost = [row for row in _open_rows(db, account["id"]) if row["state"] == "unknown" and row["broker_ref"] is None]
    if not lost:
        return {}
    bound = _bound(db, orders)
    return {row["id"]: [order for order in orders if order.ref not in bound and _matches(row, order)] for row in lost}


def _sync(path, account, facts, last=False):
    """Bring the ledger and ``_learn`` in line with a fresh read. True when an order that Schwab should still list, or that must
    be over by now, is missing: the ``last`` read of several gives it up."""
    missing = _settle_all(path, account, facts, last)
    with _reading(path) as db:
        own = _bound(db, [order for order in facts.orders or () if (order.side or "").upper() not in BUYS])
    _learn(account["id"], facts, own)
    return missing


def _settle_all(path, account, facts, last):
    """One lost order and one matching order find each other; none or several stay unknown for the owner."""
    with _reading(path) as db:
        if not _open_rows(db, account["id"]):
            return False
    with transaction(path) as db:
        _settle_orphans(db, account["id"])
        if facts.orders is None:
            return False
        orders, missing = {order.ref: order for order in facts.orders if order.ref}, False
        for row in _open_rows(db, account["id"]):
            if row["broker_ref"] in orders:
                if facts.begun >= datetime.fromisoformat(row["updated_at"]):
                    _settle(db, row, orders[row["broker_ref"]])
            elif row["broker_ref"] and row["state"] != "unknown" and facts.orders_complete and _outlived(account, row, facts.begun):
                missing = True
                if last:
                    _move(db, row, "unknown", "Schwab no longer lists this order. Look for it at Schwab, then state how much was filled.")
        if not facts.orders_complete:
            return False
        found = _candidates(db, account, facts.orders)
        wanted = [order.ref for options in found.values() for order in options]
        for intent, options in found.items():
            if len(options) == 1 and wanted.count(options[0].ref) == 1:
                row = db.execute("SELECT * FROM live_order_intents WHERE id=?", (intent,)).fetchone()
                _settle(db, row, options[0], "Found in Schwab's order list.", broker_ref=options[0].ref)
        return missing


def _outlived(account, row, begun):
    """Whether an order is older than the list that is read, or a day order whose session is over."""
    sent = datetime.fromisoformat(row["dispatched_at"])
    if begun - sent > timedelta(days=get_service().adapters[account["provider"]].order_days):
        return True
    close = _session_close(sent) if row["time_in_force"] == "day" else None
    return close is not None and begun > close + POSITIONS_LAG


async def _read(path, account, *, patient=True):
    """A fresh read, taken into the ledger. It is repeated a few times while an order is missing that Schwab should list."""
    for attempt in range(FOLLOW_READS if patient else 1):
        if attempt:
            await asyncio.sleep(FOLLOW_SECONDS)
        facts = await _facts(account)
        if not await asyncio.to_thread(_sync, path, account, facts, attempt == FOLLOW_READS - 1):
            break
    return facts


# ------------------------------------------------------------------------------- views

def _shown_order(order: Order, roles, ledger):
    role = roles[id(order)]
    kind = (order.order_type or "").upper()
    return {**public(order), "role": role, "protective": role == "exit" and "STOP" in kind,
            "intent": ledger[order.ref]["id"] if order.ref in ledger else None}


def _coverage(facts, account, hidden, now):
    """Each long holding with the part that open stop orders protect and the part an exit may sell."""
    rows = []
    stops = [order for order in facts.orders or () if "STOP" in (order.order_type or "").upper()]
    for name in dict.fromkeys(row.symbol for row in facts.positions or ()
                              if row.symbol and not row.legs and (row.long_quantity or 0) > 0):
        covered, held = _working_sells(stops, name), _held(facts.positions, name)
        unknown = held is None or covered is None or facts.orders is None
        rows.append(dict(instrument=name, quantity=None if held is None else _text(held[0]),     # None: not stated in full
                         protected=None if unknown else _text(min(covered, held[0])),
                         free_to_sell=None if (free := _free_to_sell(facts, account, name, hidden, now)) is None else _text(free)))
    return rows


def _expiring(facts, now):
    """Held contracts that expire today, with the time to close them by and the time of the reminder."""
    today, rows = now.astimezone(EASTERN).date(), []
    for item in facts.positions or ():
        if item.expiry == today and (item.long_quantity or item.short_quantity):
            cutoff = close_before(today)
            rows.append(dict(instrument=item.symbol, quantity=_text((item.long_quantity or 0) - (item.short_quantity or 0)),
                             close_before=cutoff.isoformat(), alert_at=(cutoff - ALERT_LEAD).isoformat()))
    return rows


async def orders(path, profile, account):
    """Open and recent orders from a fresh broker read, and the ledger's own orders of this account."""
    row = await asyncio.to_thread(_load, path, profile, account, trading=False)
    return await _orders_view(path, row, await _read(path, row))


async def _orders_view(path, account, facts):
    def build():
        with _reading(path) as db:
            ledger, unfinished, now = _bound(db, facts.orders or ()), _open_rows(db, account["id"]), _now()
            roles = _roles(facts.orders or (), facts.positions, ledger)
            shown = [_shown_order(order, roles, ledger) for order in facts.orders or ()]
            still = {order.ref for order in facts.orders or () if _is_open(order)}
            own = db.execute("""SELECT * FROM live_order_intents WHERE account=? AND state NOT IN ('prepared', 'void')
                                ORDER BY created_at DESC LIMIT ?""", (account["id"], RECENT)).fetchall()
            shown.sort(key=lambda order: order["entered_at"] or "", reverse=True)
            return dict(
                account=account["id"], read=facts.orders is not None, complete=facts.orders_complete, message=facts.message,
                as_of=stamp(facts.begun), open=[order for order in shown if order["ref"] in still],
                recent=[order for order in shown if order["ref"] not in still][:RECENT],
                ledger=[_shown(db, item) for item in own], positions_read=facts.positions is not None,
                positions=_coverage(facts, account["id"], _hidden(unfinished, facts), now), expiring_today=_expiring(facts, now),
                unresolved=sum(item["state"] == "unknown" for item in unfinished))
    return await asyncio.to_thread(build)


async def reconcile(path, profile, account):
    """What the owner needs to settle orders with an unknown outcome."""
    row = await asyncio.to_thread(_load, path, profile, account)
    facts = await _read(path, row)
    view = await _orders_view(path, row, facts)

    def lost():
        with _reading(path) as db:
            found = _candidates(db, row, facts.orders or ())
            refs = _bound(db, facts.orders or ())
            roles = _roles(facts.orders or (), facts.positions, refs)
            return [{**_shown(db, item), "candidates": [_shown_order(order, roles, refs) for order in found.get(item["id"], ())],
                     "resolutions": ["settled"] if item["broker_ref"] else ["matched", "not_placed"],
                     "confirm_text": _resolve_text(item)}
                    for item in _open_rows(db, row["id"]) if item["state"] == "unknown"]
    return {**view, "unknown": await asyncio.to_thread(lost), "holdings": public(facts.positions)}


def _resolve_text(row):
    return "RESOLVE " + _describe(row)


async def resolve(path, profile, intent, resolution, ref, filled, typed):
    """The owner settles an unknown order: it is one of the listed orders, it was never placed, or (for an order whose
    last report is unclear) this much of it was filled."""
    def look():
        with _reading(path) as db:
            row = _intent(db, profile, intent)
            return _account(db, profile, row["account"])
    account = await asyncio.to_thread(look)
    facts = await _read(path, account)
    if facts.orders is None or not facts.orders_complete:
        raise HTTPException(503, f"Schwab's complete order list is needed for this. {facts.message}".strip())

    def settle():
        with transaction(path) as db:
            row = _intent(db, profile, intent)
            if row["state"] != "unknown":
                raise HTTPException(409, f"This order is {row['state']} now. There is nothing to resolve.")
            if _words(typed) != _resolve_text(row):
                raise HTTPException(422, f"Type {_resolve_text(row)} to confirm.")
            if resolution == "settled":
                if row["broker_ref"] is None or any(o.ref == row["broker_ref"] and _is_open(o) for o in facts.orders):
                    raise HTTPException(409, "Only an order that ended at Schwab without a clear report can be settled by hand.")
                if (filled is None or filled > row["quantity"] or filled < Decimal(row["filled_quantity"] or 0)
                        or (row["asset_type"] == "option" and filled % 1)):
                    raise HTTPException(422, "Enter how much was filled, up to the ordered quantity. Contracts are whole.")
                _move(db, row, "filled" if filled == row["quantity"] else "cancelled", "The owner stated what was filled.",
                      filled_quantity=_text(filled))
            elif row["broker_ref"] is not None:
                raise HTTPException(409, "This order is known at Schwab. State how much was filled instead.")
            elif resolution == "not_placed":
                if _candidates(db, account, facts.orders)[row["id"]]:
                    raise HTTPException(409, "Schwab lists an order that fits. Choose it instead.")
                if facts.begun < datetime.fromisoformat(row["dispatched_at"]) + MATCH_WINDOW:
                    raise HTTPException(409, "Wait two minutes after sending: the order may still appear.")
                _move(db, row, "rejected", "The owner confirmed that this order was never placed.")
            elif not ref:
                raise HTTPException(422, "Choose the order at Schwab that this one is.")
            else:
                order = next((order for order in facts.orders if order.ref == ref), None)
                same = order and not order.legs and order.symbol == row["instrument"] and order.quantity == row["quantity"] and (
                    order.side or "").upper() == _schwab_orders.INSTRUCTIONS[row["asset_type"], row["side"]]
                if not same or ref in _bound(db, [order]):
                    raise HTTPException(409, "Choose an order for the same instrument, side and quantity that is not used yet.")
                _settle(db, row, order, "The owner matched this order.", broker_ref=ref)
            return _shown(db, _intent(db, profile, intent))
    return await asyncio.to_thread(settle)


# ------------------------------------------------------------------------------- cancel

def _read_only(db, account):
    """An account that can never trade. One that traded before may still clear its orders."""
    return bool(_untradable(account)) and _state(db, account["id"]) is None


def _cancel_allowed(path, account):
    with _reading(path) as db:
        if _read_only(db, account):
            raise HTTPException(409, "This account is read-only here. Cancel at Schwab.")
        _require_locks(path, db, role="exit", done="Nothing was cancelled. Cancel at Schwab.")


async def _cancel_orders(path, account, *, role=None, ref=None):
    """Ask Schwab to cancel its open orders (all, those of one role or a single one), then read until each one has ended or
    the reads run out. The result is what the broker reports: a cancel request says nothing about fills. An order of ours
    that Schwab does not list yet is cancelled by the id in Schwab's answer. Without that it is looked for a few times, and
    then named as not cancelled."""
    await asyncio.to_thread(_cancel_allowed, path, account)

    def pick(orders, positions):
        with _reading(path) as db:
            ledger = _bound(db, orders)
            roles, listed = _roles(orders, positions, ledger), {order.ref for order in orders if order.ref}
            missing = [row for row in _open_rows(db, account["id"]) if row["broker_ref"] not in listed
                       and role in (None, row["role"]) and ref in (None, row["broker_ref"])]
            chosen = [(order, ledger[order.ref]["id"] if order.ref in ledger else None, True) for order in orders
                      if _is_open(order) and ref in (None, order.ref) and role in (None, roles[id(order)])]
            return chosen + [(_stand_in(row), row["id"], False) for row in missing if _order_id(row["id"])], missing
    transport, results, asked, facts, missing = _transport(account), {}, set(), None, []
    for attempt in range(FOLLOW_READS):
        if attempt:
            await asyncio.sleep(FOLLOW_SECONDS)
        latest = await _read(path, account, patient=False)
        chosen, missing = await asyncio.to_thread(pick, latest.orders or (), latest.positions)
        for order, own, listed in chosen:       # each one as soon as it is seen, and once
            key = order.broker_order_id or (order.symbol, order.side, order.quantity, order.limit_price, order.entered_at)
            if key in asked:
                continue
            try:
                receipt = await transport.cancel(account["fingerprint"], order.broker_order_id)
            except Exception as error:
                receipt = _schwab_orders.Receipt("unknown", f"The cancel request failed ({type(error).__name__}).")
            if listed or receipt.outcome == "accepted":     # Schwab may not know the id of an unlisted order yet
                asked.add(key)
            results[key] = order, receipt, own
            if own:
                await asyncio.to_thread(_note_cancel, path, own, receipt)
        if latest.orders is None:
            facts = facts or latest
            continue
        facts = latest
        if not any(row["broker_ref"] or _order_id(row["id"]) for row in missing if _order_id(row["id"]) not in asked):
            break
    if facts.orders is None:
        raise HTTPException(503, f"Schwab's orders could not be read. Cancel at Schwab. {facts.message}".strip())
    get_service().invalidate(account["provider"], account["fingerprint"])
    results = list(results.values())
    for attempt in range(FOLLOW_READS if results else 0):
        if attempt:
            await asyncio.sleep(FOLLOW_SECONDS)
        facts = await _read(path, account, patient=False)
        now = {order.broker_order_id: order for order in facts.orders or () if order.broker_order_id}
        if facts.orders is not None and not any(_is_open(now.get(order.broker_order_id, order)) for order, _, _ in results):
            break
    now = {order.broker_order_id: order for order in facts.orders or () if order.broker_order_id}
    shown = []
    for order, receipt, own in results:
        last = now.get(order.broker_order_id)
        unseen = "" if last or not own else " Schwab does not list this order. Check there that it was cancelled."
        shown.append(dict(ref=order.ref, intent=own, symbol=order.symbol, side=order.side, quantity=_text(order.quantity),
                          request=receipt.outcome, message=receipt.message + unseen, ended=bool(last) and not _is_open(last),
                          broker_status=last.raw_status if last else None,
                          filled=_text(last.filled) if last else None))
    for row in missing:
        if row["id"] in {own for _, _, own in results}:
            continue
        shown.append(dict(ref=row["broker_ref"], intent=row["id"], symbol=row["instrument"], side=row["side"].upper(),
                          quantity=str(row["quantity"]), request="not_sent", ended=False, broker_status=None,
                          filled=row["filled_quantity"], message="Schwab does not list this order yet. Look for it at Schwab "
                          "and cancel it there." if row["broker_ref"] else
                          "It is not known whether Schwab has this order. Look for it at Schwab."))
    return shown, facts


def _stand_in(row):
    """An order of ours that Schwab took and does not list yet, as far as it is known."""
    return Order(_order_id(row["id"]), row["broker_ref"], row["instrument"], row["side"].upper(), Decimal(row["quantity"]),
                 None, None, None, None, None, "working", None)


def _note_cancel(path, intent, receipt):
    with transaction(path) as db:
        state = db.execute("SELECT state FROM live_order_intents WHERE id=?", (intent,)).fetchone()["state"]
        _event(db, intent, state, state, f"Cancel requested. {receipt.message}", receipt.status and str(receipt.status))


SEEN = ("account", "read", "complete", "message", "as_of", "open", "positions_read", "positions")


async def _after(path, account, results, facts):
    return dict(cancelled=results, **{name: value for name, value in (await _orders_view(path, account, facts)).items()
                                      if name in SEEN})


async def cancel(path, profile, account, ref):
    row = await asyncio.to_thread(_load, path, profile, account)
    results, facts = await _cancel_orders(path, row, ref=ref)
    if not results:
        raise HTTPException(404, "This order is not open at Schwab any more.")
    return await _after(path, row, results, facts)


async def cancel_entries(path, profile, account):
    """Every open order that adds risk. One whose purpose is unclear is left alone and stays in ``open``."""
    row = await asyncio.to_thread(_load, path, profile, account)
    await asyncio.to_thread(_void_prepared, path, row, "entry")
    return await _after(path, row, *await _cancel_orders(path, row, role="entry"))


def _void_prepared(path, account, role=None):
    """Only when the cancel itself is allowed: a refusal changes nothing."""
    _cancel_allowed(path, account)
    with transaction(path) as db:
        _void(db, "account=? AND role=coalesce(?, role)", (account["id"], role), "Open orders were cancelled.")


CANCEL_ALL = "CANCEL ALL"


async def cancel_all(path, profile, account, typed):
    """Every open order. Without the typed words it only says which protective orders would go too."""
    row = await asyncio.to_thread(_load, path, profile, account)
    if _words(typed) != CANCEL_ALL:
        view = await _orders_view(path, row, await _read(path, row))
        raise HTTPException(409, dict(message="This also cancels the orders that protect your positions.",
                                      confirm_text=CANCEL_ALL, orders=view["open"],
                                      protective=[order for order in view["open"] if order["protective"]]))
    await asyncio.to_thread(_void_prepared, path, row)
    return await _after(path, row, *await _cancel_orders(path, row))


def discard(path, profile, intent):
    """The owner closed or changed the ticket."""
    with transaction(path) as db:
        row = _intent(db, profile, intent)
        if row["state"] == "prepared":
            _move(db, row, "void", "Discarded by the owner.")
        return _shown(db, _intent(db, profile, intent))


# ------------------------------------------------------------------------------- liquidate

def _phrase(words, account):
    digits = account["mask"][-4:]
    return f"{words} {digits}" if digits.isdecimal() else words


async def prepare_liquidation(path, profile, session, account):
    """One market sell for each long holding, to be confirmed together. Nothing is sent or cancelled yet."""
    row = await asyncio.to_thread(_load, path, profile, account)
    facts, now, batch = await _read(path, row), _now(), uuid4().hex
    if not _regular_hours(now):
        raise HTTPException(409, "Liquidating uses market orders, which are available during regular hours only.")
    if facts.positions is None or facts.orders is None:
        raise HTTPException(503, f"Schwab's positions and orders could not be read just now. {facts.message}".strip())
    if problem := _clock_problem(facts):        # its sells would be refused after the open orders were cancelled
        raise HTTPException(409, problem)
    items, skipped = [], []
    for name in dict.fromkeys(position.symbol for position in facts.positions):
        held = _held(facts.positions, name)
        long, short = held or (Decimal(0), Decimal(0))
        certain, seconds = _certain(facts, account, name, long, now) if facts.orders_complete else (long, 0)
        quantity = int(certain.to_integral_value(rounding=ROUND_FLOOR))
        values = [position.market_value for position in facts.positions if position.symbol == name]
        value = None if None in values or not long else sum(values) * quantity / long
        kind = next(position.asset_type for position in facts.positions if position.symbol == name)
        try:
            if short or not 0 < long <= 1_000_000 or kind != _fields(name)["asset_type"]:
                raise ValueError("Close this position at Schwab.")
            order = ticket("sell", name, quantity, "market", None, None, "day", "normal", None)
            if quantity:
                items.append((order, value))
            if certain < long:
                skipped.append(dict(instrument=name, quantity=_text(long - quantity), reason=_wait_text(long - certain, seconds)))
            elif long != quantity:
                skipped.append(dict(instrument=name, quantity=_text(long - quantity), reason="Sell the fraction at Schwab."))
        except ValueError as error:
            skipped.append(dict(instrument=name, quantity=held and _text(long or short), reason=str(error)))
    typed = _phrase("LIQUIDATE", row)

    def save():
        with transaction(path) as db:
            _void(db, "account=?", (account,), "The owner prepared a liquidation.")
            saved = [_save_intent(db, profile, session, row, order, _Review(), typed, now, batch) for order, _ in items]
            closed = [lock for lock in _locks(path, db, row, "exit") if not lock["open"]]
            return saved, closed, _bound(db, facts.orders)
    saved, closed, ledger = await asyncio.to_thread(save)
    roles = _roles(facts.orders, facts.positions, ledger)
    return dict(
        batch=batch if saved else None, confirm_text=typed, expires_at=saved[0]["consent_expires_at"] if saved else None,
        positions=[dict(intent=intent["id"], instrument=order["instrument"], quantity=order["quantity"], value=_money(value))
                   for intent, (order, value) in zip(saved, items)],
        skipped=skipped, cancels=[_shown_order(order, roles, ledger) for order in facts.orders if _is_open(order)], locks=closed,
        warnings=["Every open order is cancelled first, also those that protect your positions.",
                  "Market orders can fill below the values shown."])


async def confirm_liquidation(path, profile, session, account, batch, typed):
    """Cancel the open orders, then sell each reviewed holding, one order at a time. An order whose holding is not free
    (a cancel that Schwab has not confirmed) is not sent and says so."""
    def admit():
        with transaction(path) as db:
            row = _account(db, profile, account)
            items = db.execute("SELECT * FROM live_order_intents WHERE batch=? AND account=? AND profile=? ORDER BY rowid",
                               (batch, account, profile)).fetchall()
            if not items:
                raise HTTPException(404, "Liquidation not found.")
            waiting = [item for item in items if item["state"] == "prepared" and item["confirmed_at"] is None]
            if len(waiting) < len(items):
                return row, items, False        # confirmed or void before: only its status is returned
            _require_locks(path, db, row, "exit")
            if items[0]["session"] != session:
                raise HTTPException(409, "This liquidation was prepared in another session. Prepare it again.")
            if _words(typed) != items[0]["typed_text"]:
                raise HTTPException(422, f"Type {items[0]['typed_text']} to confirm.")
            if lapsed := _now() >= datetime.fromisoformat(items[0]["consent_expires_at"]):
                _void(db, "batch=?", (batch,), "The confirmation expired.")
            else:
                db.execute("UPDATE live_order_intents SET confirmed_at=? WHERE batch=?", (stamp(_now()), batch))
        if lapsed:
            raise HTTPException(409, "The confirmation expired. Prepare the liquidation again.")
        return row, items, True
    row, items, admitted = await asyncio.to_thread(admit)
    results, problem = [], None
    if admitted:
        try:
            results, _ = await _cancel_orders(path, row)
        except HTTPException as error:
            problem = error.detail
        for item in items:
            await _liquidate_one(path, profile, session, row, item)
    view = await _orders_view(path, row, await _read(path, row))
    statuses = [await asyncio.to_thread(_status_of, path, profile, item["id"]) for item in items]
    return dict(batch=batch, cancelled=results, problem=problem, orders=statuses, **{name: view[name] for name in SEEN})


async def _liquidate_one(path, profile, session, account, item):
    try:
        await _admit(path, profile, session, account, item, batch=True)
    except HTTPException as error:
        reason = error.detail
        if isinstance(reason, dict):        # the message names the failed checks already, but not the closed locks
            reason = " ".join([reason["message"], *(lock["detail"] for lock in reason.get("locks", ()))])

        def void():
            with transaction(path) as db:
                _void(db, "id=?", (item["id"],), reason)
        await asyncio.to_thread(void)


# ------------------------------------------------------------------------------- switches, limits and activation

def status(path, profile):
    with _reading(path) as db:
        rows = db.execute("SELECT id FROM live_accounts WHERE profile=? AND kind='broker' AND status='active' ORDER BY created_at",
                          (profile,)).fetchall()
        switch, reason = _state(db, "global"), _kill_reason(db)
        locks = [lock for lock in _locks(path, db) if lock["id"] != "kill"]
        return dict(
            locked=not all(lock["open"] for lock in locks), locks=locks, consent_seconds=CONSENT_SECONDS,
            kill=dict(on=reason is not None, reason=reason, by_setting=_killed_by_setting(),
                      since=switch["killed_at"] if switch else None, note=switch["kill_reason"] if switch else None,
                      rearm_text=REARM),
            fees=dict(option_per_contract=str(OPTION_FEE_PER_CONTRACT), stock=str(STOCK_COMMISSION)),
            typed_above=dict(value=str(TYPED_NOTIONAL), equity_pct=str(TYPED_EQUITY_PCT)),
            suggested_limits=SUGGESTED_LIMITS, accounts=[_account_status(path, db, profile, row["id"]) for row in rows])


def _account_status(path, db, profile, account):
    try:
        row = _account(db, profile, account)
    except HTTPException as error:
        row = db.execute("SELECT * FROM live_accounts WHERE id=?", (account,)).fetchone()
        return dict(account=account, provider=row["provider"], name=row["name"], mask=row["mask"], orders_available=False,
                    can_cancel=False, reason=error.detail)
    state, problem = _state(db, account), _activation_problem(db, row)
    return dict(account=account, provider=row["provider"], name=row["name"], mask=row["mask"],
                orders_available=row["execution"] == "locked", reason=_untradable(row),
                can_cancel=not _read_only(db, row) and all(lock["open"] for lock in _locks(path, db, role="exit")),
                active=problem is None, problem=problem, activated_at=state and state["activated_at"],
                rearm_needed=bool(state is None or state["rearm_needed"]), rearm_text=REARM,
                activation_text=_phrase("ACTIVATE LIVE TRADING", row),
                limits=_limits(db, account),
                unresolved=sum(item["state"] == "unknown" for item in _open_rows(db, account)))


def set_limits(path, profile, account, limits):
    """Save the limits. A change switches the account off until the owner activates it with the new ones."""
    values = {name: _text(value) if isinstance(value, Decimal) else int(value) for name, value in limits.items()}
    with transaction(path) as db:
        _account(db, profile, account)
        before = _limits(db, account)
        db.execute(f"""INSERT INTO live_risk_limits (account, {', '.join(LIMITS)}, updated_at) VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(account) DO UPDATE SET {', '.join(f'{name}=excluded.{name}' for name in (*LIMITS, 'updated_at'))}""",
                   (account, *(values[name] for name in LIMITS), stamp(_now())))
        if before != _limits(db, account):
            _switch_off(db, account, "The limits changed.")
        return _account_status(path, db, profile, account)


def _switch_off(db, account, reason):
    db.execute("UPDATE live_execution_state SET activated_at=NULL, rearm_needed=1, updated_at=? WHERE scope=?",
               (stamp(_now()), account))
    _void(db, "account=?", (account,), reason)


async def activate(path, profile, account, typed):
    """Save the owner's activation, after typed words, limits and a clean fresh read. It opens lock 3 only: buying also needs
    this account's own re-arm."""
    row = await asyncio.to_thread(_load, path, profile, account)
    if _words(typed) != _phrase("ACTIVATE LIVE TRADING", row):
        raise HTTPException(422, f"Type {_phrase('ACTIVATE LIVE TRADING', row)} to activate this account.")
    facts = await _read(path, row)
    if None in (facts.balances, facts.positions, facts.orders) or not facts.orders_complete:
        raise HTTPException(503, f"Schwab's balances, positions and orders must be readable first. {facts.message}".strip())

    def save():
        with transaction(path) as db:
            now, current, limits = stamp(_now()), _account(db, profile, account), _limits(db, account)
            if problem := _untradable(current):
                raise HTTPException(409, problem)
            if facts.account_type not in ("cash", "margin"):
                raise HTTPException(409, "Schwab does not report this as a cash or margin account now.")
            if limits is None:
                raise HTTPException(409, "Set this account's limits first.")
            if any(item["state"] in ("unknown", "dispatching") for item in _open_rows(db, account)):
                raise HTTPException(409, "An earlier order has an unknown outcome. Resolve it first.")
            db.execute("""INSERT INTO live_execution_state (scope, account, kind, activated_at, generation, confirmation_hash,
                          limits, rearm_needed, updated_at) VALUES (?, ?, 'broker', ?, ?, ?, ?, ?, ?) ON CONFLICT(scope) DO UPDATE SET
                          activated_at=excluded.activated_at, generation=excluded.generation, limits=excluded.limits,
                          confirmation_hash=excluded.confirmation_hash, rearm_needed=excluded.rearm_needed,
                          updated_at=excluded.updated_at""",
                       (account, account, now, current["generation"], sha256(_words(typed).encode()).hexdigest(),
                        json.dumps(limits), 1, now))
            return _account_status(path, db, profile, account)
    return await asyncio.to_thread(save)


def deactivate(path, profile, account):
    with transaction(path) as db:
        _account(db, profile, account)
        _switch_off(db, account, "The account was switched off.")
        return _account_status(path, db, profile, account)


async def kill(path, profile, reason):
    """Stop every entry at once, whatever the locks say, then ask for the cancellation of open entry orders. Orders that
    protect a position stay, and exits stay available. The switch is saved by itself first: nothing that fails after it,
    here or at a broker, can take it back."""
    def engage():
        with transaction(path) as db:
            now = stamp(_now())
            db.execute("""INSERT INTO live_execution_state (scope, killed, killed_at, kill_reason, updated_at) VALUES ('global', 1, ?, ?, ?)
                          ON CONFLICT(scope) DO UPDATE SET killed=1, killed_at=CASE killed WHEN 1 THEN killed_at ELSE excluded.killed_at END,
                          kill_reason=excluded.kill_reason, updated_at=excluded.updated_at""", (now, redact(reason or "")[:200], now))
            db.execute("UPDATE live_execution_state SET rearm_needed=1, updated_at=? WHERE scope<>'global'", (now,))

    def void():
        with transaction(path) as db:
            _void(db, "role='entry'", (), "The kill switch was pulled.")

    def active():
        with _reading(path) as db:
            return db.execute("""SELECT a.*, b.connected_at AS generation FROM live_execution_state s
                                 JOIN live_accounts a ON a.id=s.account JOIN broker_bindings b ON b.provider=a.provider
                                 AND b.token_owner=a.profile AND b.connected_at IS NOT NULL
                                 WHERE a.status='active' AND a.provider='schwab'""").fetchall()
    await asyncio.to_thread(engage)
    notes = ["Protective orders were left in place, and you can still sell.",
             "Check at Schwab that no order you do not want is open."]

    async def attempt(work, *args, problem, default=None):
        try:
            return await asyncio.to_thread(work, *args)
        except Exception as error:
            log.error("A step after the kill switch failed (%s).", type(error).__name__)
            notes.append(problem)
            return default
    await attempt(void, problem="Prepared orders could not be marked as void. The kill switch refuses them all the same.")
    rows = await attempt(active, problem="Your accounts could not be read, so no order was cancelled. Cancel at Schwab.", default=[])

    async def clear(row):
        try:
            return await _after(path, row, *await _cancel_orders(path, row, role="entry"))
        except HTTPException as error:
            return dict(account=row["id"], problem=error.detail)
        except Exception as error:      # one account must not keep the others from being cleared
            log.error("Cancelling after the kill switch failed (%s).", type(error).__name__)
            return dict(account=row["id"], problem="The open orders could not be cancelled. Cancel them at Schwab.")
    done = [await clear(row) for row in rows]       # one after the other: they share the reader of one login
    shown = await attempt(status, path, profile, problem="The status could not be read. The kill switch is on.")
    return dict(killed=True, accounts=[result for row, result in zip(rows, done) if row["profile"] == profile], notes=notes,
                status=shown)


REARM = "RE-ARM"


def rearm(path, profile, typed):
    """Release the general kill switch, and nothing else: each account stays blocked until its own profile re-arms it. It
    never works against a setting."""
    if _words(typed) != REARM:
        raise HTTPException(422, f"Type {REARM} to allow entries again.")
    if names := _killed_by_setting():
        raise HTTPException(409, f"{' and '.join(names)} is set. Remove it first.")
    with transaction(path) as db:
        db.execute("UPDATE live_execution_state SET killed=0, killed_at=NULL, kill_reason=NULL, updated_at=? WHERE scope='global'",
                   (stamp(_now()),))
    return status(path, profile)


def rearm_account(path, profile, account, typed):
    """The owner allows entries of one activated account again, after an activation, a restart or a kill."""
    with transaction(path) as db:
        row = _account(db, profile, account)
        if _words(typed) != REARM:
            raise HTTPException(422, f"Type {REARM} to allow entries again.")
        if _kill_reason(db) is not None:
            raise HTTPException(409, "The kill switch is on. Release it first.")
        if problem := _activation_problem(db, row):
            raise HTTPException(409, problem if "Activate" in problem else f"{problem} Activate it first.")
        db.execute("UPDATE live_execution_state SET rearm_needed=0, updated_at=? WHERE scope=?", (stamp(_now()), account))
        return _account_status(path, db, profile, account)
