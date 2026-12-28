"""Owner-entered LIVE orders (Prompt 87 E-be), locked. The only module that may import the brokers' write transports.

Five locks stand before every order: (1) ``LIVE_EXECUTION_ACTIVATION_ALLOWED`` below, (2) ``BULLWARD_LIVE_EXECUTION=1`` in
``.env`` itself, (3) the owner's activation of the account, (4) a confirmation of the exact order within 60 seconds and (5)
the kill switch, which stops every entry and all of live automation but its protective stops, and never an exit of the owner's.
Cancelling needs locks 1 and 2. While lock 1 is off nothing here
reaches a transport. No model is asked anything in this module.

An order is an intent: ``prepared`` by the ticket, claimed once by the confirmation, written as ``dispatching`` before the
request leaves, then ``accepted``, ``rejected`` or ``unknown``. An ``unknown`` order is never sent again: the broker's own
order list settles it, or the owner does. Everything the owner is shown about fills comes from the broker. SQLite work runs
in threads and no transaction is open during a request. Use it from the app's event loop.

Live automation (Prompt 87 F, locked too) sends through ``submit_for_run`` and nothing else. No route reaches that: it has
its own claim, with two more locks, the run's lease, arming and lot in place of the owner's confirmation."""
import asyncio
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal
from functools import partial
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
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
# The same for every order of live automation, which needs both.
LIVE_AUTOMATION_ACTIVATION_ALLOWED = False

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
MISSING_EXIT_REASON = "Two complete Schwab order lists after the matching window show the sell was never placed."
MISSING_EXIT_READ_GAP = timedelta(seconds=5)
LOSS_CANCEL_INTERVAL = timedelta(seconds=30)
REPLACE_ALERT = "Urgent replacement review:"
FOLLOW_READS, FOLLOW_SECONDS = 3, 1.0           # until the broker lists an order, and says how a cancelled one ended
RECORD_WAITS = (0.2, 1.0)                       # before each further try to save the broker's answer
CLOCK_SLACK = timedelta(seconds=3)              # how far a clock may be off before the times of fills mean nothing
REQUEST_TIME = timedelta(seconds=10)            # an answer this slow hides as much of a wrong clock: 3 s to connect, 6 to read, 1 rounded
# How long after a fill Schwab's positions may still be without it, at most: 120 s (to be measured at Gate D-RO) and the room above.
POSITIONS_LAG = timedelta(seconds=120) + CLOCK_SLACK + REQUEST_TIME
EXTENDED_HOURS = timedelta(hours=4)             # after the regular close, an order entered at Schwab can still fill
EVERYTHING = Decimal(10**9)                     # sold, when an order does not say how much
RECENTLY_SENT = timedelta(minutes=15)           # longer than any confirmation can wait and a request can take
RECENT = 50
HOLDER, LEASE_SECONDS = uuid4().hex, 30         # this process, in the lease of the automation engine
RISK_SLACK = Decimal("1.01")                    # equity moves between the plan and the claim
RUN_TRIES = 3                                   # with new facts, while another order of the account is in the way
SIGNAL_AGE = timedelta(seconds=90)              # how old a completed candle may be when its entry is sent
UNFINISHED_LOT = "state IN ('opening', 'open', 'closing', 'lost_track')"       # as the partial indexes say it
UNREAD = timedelta(seconds=120)                 # after this, what the last complete read said of a lot counts as old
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
_draining = False
_order_ids: dict[str, tuple] = {}       # intent -> (Schwab's own order id, when): memory only, for ``MATCH_WINDOW``
_sales: dict[str, dict] = {}            # account -> {instrument: _Sales}, see "what the positions may not show yet"
_buys: dict[str, dict] = {}             # account -> recently observed buy fills with their costs
_looked: dict[str, tuple] = {}          # account -> (when its last complete read began, wall clock minus monotonic clock)
_sales_lock = Lock()
_missed: Counter = Counter()            # account -> engine reads in a row that lacked an order Schwab should list
_ledger_lock = Lock()
_loss_lock = Lock()
_loss_pending: dict[tuple[str, str], dict] = {}
_loss_cancel_at: dict[tuple[str, str], datetime] = {}
_missing_exits: dict[tuple, datetime] = {}
_liquidation_exits_reviewed: dict[str, frozenset[str]] = {}


def _now():
    return datetime.now(UTC)


def _money(value):
    return None if value is None else format(value.quantize(Decimal("0.01")), "f")


def et(moment, now=None):
    """4:00 PM ET, with the day when it is not that of ``now``."""
    local = moment.astimezone(EASTERN)
    day = f"{local:%b} {local.day}, " if now and local.date() != now.astimezone(EASTERN).date() else ""
    return f"{day}{local.hour % 12 or 12}:{local:%M %p} ET"


# ------------------------------------------------------------------------------- locks

def _killed_by_setting():
    """A kill switch counts wherever it is set, and any value but an explicit "off" sets it."""
    return [name for name in KILL_SETTINGS if any(
        value.strip().lower() not in ("", "0", "false", "no", "off")
        for value in (os.environ.get(name, ""), settings.file_setting(name)))]


def _state(db, scope):
    return db.execute("SELECT * FROM live_execution_state WHERE scope=?", (scope,)).fetchone()


def kill_reason(db):
    """Why entries are stopped everywhere, or None. A missing row counts as a kill."""
    if names := _killed_by_setting():
        return f"{' and '.join(names)} is set."
    row = _state(db, "global")
    return None if row and not row["killed"] else "The kill switch is on."


def kill_mode(db):
    if _killed_by_setting():
        return "halt_all"
    row = _state(db, "global")
    return (row["kill_mode"] if row else "halt_all") if not row or row["killed"] else None


def halted_sale_reason(db):
    return kill_reason(db) if kill_mode(db) == "halt_all" else None


def limits_of(db, account):
    row = db.execute("SELECT * FROM live_risk_limits WHERE account=?", (account,)).fetchone()
    return row and {**{name: row[name] for name in LIMITS}, "options_allowed": bool(row["options_allowed"])}


def _activation_problem(db, account, role="entry"):
    row = _state(db, account["id"])
    if row is None or row["activated_at"] is None:
        return "This account is not activated for live orders."
    if row["generation"] != account["generation"]:
        return "The brokerage was connected again. Activate the account again."
    if role == "entry" and json.loads(row["limits"]) != limits_of(db, account["id"]):
        return "The limits changed. Activate the account again."
    return None


def execution_unlocked():
    return LIVE_EXECUTION_ACTIVATION_ALLOWED is True and settings.file_setting("BULLWARD_LIVE_EXECUTION") == "1"


def _locks(path, db, account=None, role="entry"):
    """The locks for an order of this account (or for a cancel, without one), except the per-order confirmation."""
    rows = [("code", "Live execution in the code", LIVE_EXECUTION_ACTIVATION_ALLOWED is True,
             "Live execution is locked in the code."),
            ("setting", "BULLWARD_LIVE_EXECUTION in .env", settings.file_setting("BULLWARD_LIVE_EXECUTION") == "1",
             "BULLWARD_LIVE_EXECUTION is not 1 in the .env file.")]
    if account is not None:
        problem = _activation_problem(db, account, role)
        rows.append(("account", "Account activation", problem is None, problem))
    if role == "entry":
        problem = kill_reason(db)
        rows.append(("kill", "Kill switch released", problem is None, problem))
        if account is not None:
            state = _state(db, account["id"])
            rows.append(("rearm", "Entries re-armed", bool(state) and not state["rearm_needed"],
                         "Buying stays blocked after an activation, a restart or a kill until you re-arm this account."))
    if role != "cancel" and str(path) not in _ready:
        rows.append(("recovery", "Startup check", False,
                     "Unfinished orders have not passed the startup check. Bullward will retry."))
    return _lock_rows(rows)


def _lock_rows(rows):
    return [dict(id=key, name=name, open=bool(is_open), detail=None if is_open else detail)
            for key, name, is_open, detail in rows]


def _require_locks(path, db, account=None, role="entry", done="No order was sent."):
    _require_open(_locks(path, db, account, role), done)


def _require_open(locks, done="No order was sent."):
    if closed := [lock for lock in locks if not lock["open"]]:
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


# A copy of the database put back does not know what was sent after it was made. ``<database>.live-ledger.json`` beside it
# does: the newest order that was sent and the kill switch, as the database had them. It holds no account data.

def _ledger(path):
    """Named after its database: another one in the same folder has a note of its own."""
    return Path(path).with_name(f"{Path(path).stem}.live-ledger.json")


def _note_ledger(path):
    """Write the file anew: after the commit of a claim and before its request, after a kill and after a release. False when
    that failed."""
    try:
        with _ledger_lock:
            with _reading(path) as db:
                sent = db.execute("SELECT intent, at FROM live_order_events WHERE to_state='dispatching' ORDER BY id DESC LIMIT 1").fetchone()
                switch = _state(db, "global")
            note = dict(intent=sent and sent["intent"], at=sent and sent["at"], killed=switch is None or bool(switch["killed"]))
            if note["killed"]:
                note["kill_mode"] = switch["kill_mode"] if switch else "halt_all"
            schwab.write_token_file(_ledger(path), note)
        return True
    except Exception as error:
        log.error("The note of the last live order could not be written (%s).", type(error).__name__)
        return False


def _check_ledger(path):
    """Pull the kill switch when the database is older than the file. No file: nothing was ever sent."""
    check = "Check positions, orders and stops at Schwab, then release."
    with transaction(path) as db:
        try:
            seen = json.loads(_ledger(path).read_text(encoding="utf-8"))
            sent = seen["intent"] is None or db.execute(
                "SELECT 1 FROM live_order_intents WHERE id=? AND dispatched_at IS NOT NULL", (str(seen["intent"]),)).fetchone()
            switch = _state(db, "global")
            missing_kill = seen["killed"] and (not switch or not switch["killed"] or (
                seen.get("kill_mode", "halt_all") != "kill_new_risk" and switch["kill_mode"] == "kill_new_risk"))
            problem = (f"The database is older than the last live order. {check}" if not sent else
                       f"The database does not have the last kill. {check}" if missing_kill else None)
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError):
            problem = f"The note of the last live order cannot be read. {check}"
        if problem:
            _engage(db, problem)


def recover(path):
    """At every start, before anything can be sent: a database that is older than the last live order is noticed, an order
    that was on its way when the process ended has an unknown outcome, unconfirmed orders lapse, and entries wait for the
    owner to re-arm them."""
    _check_ledger(path)
    with transaction(path) as db:
        for row in _unfinished(db, "dispatching"):
            _move(db, row, "unknown", "Bullward stopped before Schwab's answer was recorded.")
        _void(db, "1", (), "Bullward restarted before this order was sent.")
        db.execute("UPDATE live_execution_state SET rearm_needed=1, epoch=epoch+1, updated_at=? WHERE activated_at IS NOT NULL",
                   (stamp(_now()),))
    _ready.add(str(path))


def resume_claims(path):
    global _draining
    _ready.discard(str(path))
    _draining = False


def _require_accepting_claims():
    if _draining:
        raise HTTPException(503, "Bullward is shutting down. No new LIVE order can be claimed.")


async def drain(timeout):
    """Fence new claims and give claimed orders time to record their receipt."""
    global _draining
    _draining = True
    if _tasks:
        _, pending = await asyncio.wait(tuple(_tasks), timeout=max(0, timeout))
        return not pending
    return True


@contextmanager
def block_write_transports(on_attempt):
    """Record and block writes while running the paper-only verification harness."""
    def blocked(provider):
        async def send(*args, **kwargs):
            on_attempt(f"{provider} order transport")
            raise PermissionError("The broker order transport is blocked during verification.")
        return send

    schwab_send, webull_send = _schwab_orders.SchwabOrders._send, _webull_orders.WebullOrders._send
    try:
        _schwab_orders.SchwabOrders._send = blocked("Schwab")
        _webull_orders.WebullOrders._send = blocked("Webull")
        yield
    finally:
        _schwab_orders.SchwabOrders._send = schwab_send
        _webull_orders.WebullOrders._send = webull_send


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
    excluded_refs: frozenset = frozenset()
    replacement_credit: Decimal = Decimal(0)


async def _facts(account, order=None, *, owner=True):
    """Read the account past every cache, and the quote of the order's instrument. A failed read leaves its part empty.

    Schwab is asked for the positions first and for the orders after that, so an order that fills in between is over in the
    one and missing in the other. For an exit ``_learn`` counts such sells. For an entry everything is read once more when a
    fill can be that new, or when our clock cannot tell: these positions are newer than the first order list, and ``_claims``
    counts what was open in either list."""
    facts, quotes = await asyncio.gather(_snapshot(account, owner), _quotes(order))
    if order is not None and order["role"] == "entry" and facts.orders and (
            _clock_problem(facts) or any(_may_be_new(row, facts.begun) for row in facts.orders)):
        again = await _snapshot(account, owner)
        facts = replace(again, before=facts.orders, orders_complete=facts.orders_complete and again.orders_complete)
    return replace(facts, **quotes)


def _may_be_new(row: Order, begun):
    """Whether this order can have filled after the positions were read. A fill without a time can be new."""
    if row.filled == 0 or (row.filled is None and not row.fills and _is_open(row)):
        return False
    return not row.fills or any(fill.time is None or fill.time > begun - POSITIONS_LAG for fill in row.fills)


async def _snapshot(account, owner=True):
    """For the automation engine (not ``owner``) the read is just as new, but it leaves the owner's cached view alone and
    never cuts short the time that the reader gives a failing Schwab."""
    for intent in [key for key in list(_order_ids) if _order_id(key) is None]:
        _order_ids.pop(intent, None)
    service = get_service()
    if owner:
        service.invalidate(account["provider"], account["fingerprint"])
    begun = service.now()
    linked = frozenset({account["fingerprint"]})
    snapshot = await service.snapshot(account["provider"], linked=linked, fresh=True)
    if owner and snapshot.as_of < begun and snapshot.state is not State.RATE_LIMITED:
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
        client = schwab.get_client()
        if expiry is None:
            found = await client.quotes([name], for_order=True)
        else:
            body = await client._get_json(schwab.QUOTES_PATH, {"symbols": f"{schwab.to_schwab_symbol(name)},{underlying}",
                                          "fields": "quote,reference", "indicative": "false"}, for_order=True)
            found = {}
            for key, entry in body.items():
                if not isinstance(entry, dict) or not isinstance(entry.get("quote"), dict):
                    continue
                quote = schwab.normalize_quote(entry, int(_now().timestamp() * 1000))
                metadata = (entry, entry["quote"], entry.get("reference"))
                quote["option_multipliers"] = [source[field] for source in metadata if isinstance(source, dict)
                                               for field in ("multiplier", "contractMultiplier", "optionMultiplier")
                                               if source.get(field) is not None]
                found[schwab.compact_symbol(key)] = quote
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
    orders = [first.pop(order.ref, order) for order in facts.orders or ()] + list(first.values())
    return [order for order in orders if order.ref not in facts.excluded_refs]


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
    if facts.ahead is None:
        return "Schwab's answer does not say what time it is there, so it is not certain what was sold a moment ago. Sell at Schwab."
    if abs(facts.ahead) <= CLOCK_SLACK:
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
        clock_skew = abs(clock - reference) > CLOCK_SLACK or bool(_clock_problem(facts))
        _learn_buys(account, facts, now, looked, clock_skew)
        if clock_skew:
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


def _learn_buys(account, facts, now, looked, clock_skew):
    """Keep fill increments until the account snapshot has had time to reflect them."""
    observed = _buys.setdefault(account, {})
    listed = {}
    for order in (*facts.before, *facts.orders):
        if order.ref and ((order.side or "").upper() in BUYS or any(leg.side in BUYS for leg in _legs(order))):
            old = listed.get(order.ref)
            if old is None or (order.filled or 0) >= (old.filled or 0):
                listed[order.ref] = order
    for ref, order in listed.items():
        leg = _legs(order)[0]
        units = order.filled
        if units is None and _is_open(order):
            continue
        units = order.quantity if units is None else units
        if units == 0:
            continue
        previous, known, price, name = observed.get(ref, ([], Decimal(0), None, leg.underlying))
        stated = order.average_fill_price or order.limit_price
        if stated and stated > 0 and not order.legs:
            price = max(price or 0, stated * _units(leg))
        if units is None:
            units = EVERYTHING  # No trustworthy fill quantity: exposure must stay unknown during the lag.
            price = None
        if units > known:
            previous += _dated(order, leg.symbol, known, units, now, looked)
        observed[ref] = previous, max(known, units), price, name
    for ref, (parts, units, price, name) in list(observed.items()):
        if clock_skew and ref in listed:
            parts = [(quantity, now) for quantity, _ in parts]
        if ref not in listed and not any(at > now - POSITIONS_LAG for _, at in parts):
            del observed[ref]
        else:
            observed[ref] = parts, units, price, name


def _buy_costs(account, facts, now):
    cutoff = min(facts.begun, now) - POSITIONS_LAG
    with _sales_lock:
        costs = {}
        for parts, _, price, name in _buys.get(account, {}).values():
            quantity = sum(units for units, at in parts if at > cutoff)
            if quantity:
                if price is None or name is None:
                    return None
                costs[name] = costs.get(name, Decimal(0)) + quantity * price
        return costs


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


def _free_to_sell(facts, account, name, hidden, now, put_back=False):
    """Whole units of a holding that an exit may sell: what is there for certain, minus what open sell orders claim, minus
    our own orders Schwab does not show. None when Schwab does not state enough to know, or our clock is off. A stop that
    is put back does not wait for the clock: ``_certain`` then counts every known sell as just made."""
    if facts.positions is None or facts.orders is None or _doubt(facts, name, put_back):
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


def untradable(account):
    """Why this account can never be activated as it stands, or None. The database refuses the activation too."""
    if account["execution"] == "locked":
        return None
    if account["account_class"] != "taxable":
        return "Retirement accounts are read-only here. Only an account you marked as taxable can trade."
    return "Schwab has not reported this as a cash or margin account. Refresh the account first."


def _evaluate(db, account, order, facts, now, *, own=None, put_back=False, cancelled_stops=(), protection_fill=0,
              market_buy=False, loss=None):
    """Every check of one order against fresh facts and the ledger. ``own`` is the order's intent, once it has one.
    ``put_back``: a stop that automation took away a moment ago, see ``_puts_back``."""
    review = _Review()
    ledger = [row for row in _open_rows(db, account["id"]) if row["id"] != own and row["id"] not in cancelled_stops
              and row["broker_ref"] not in facts.excluded_refs]
    hidden = _hidden(ledger, facts)
    review.gate("fresh_account", facts.positions is not None and facts.orders is not None,
                "Positions and orders were read just now.",
                f"Schwab's positions and orders could not be read just now. {facts.message}".strip())
    if order["order_type"] == "market" or market_buy:
        review.gate("market_hours", _regular_hours(now), "The market is open.",
                    "Market orders are available during regular hours only.")
    _price(review, order, facts, now)
    if review.price is not None:
        review.value = review.price * order["quantity"] * _multiplier(order)
    review.fees = OPTION_FEE_PER_CONTRACT * order["quantity"] if order["asset_type"] == "option" else STOCK_COMMISSION
    if order["role"] == "exit":
        _exit_gates(review, account, order, facts, hidden, now, put_back, protection_fill)
    else:
        _entry_gates(review, db, account, order, facts, now, ledger, hidden, market_buy, loss)
    return review


def _doubt(facts, name, put_back=False):
    """Why a sale has to wait for a cleaner read, or None: the order list is cut off, or its times mean nothing."""
    if not facts.orders_complete:
        return f"Schwab listed only a part of the orders, so it is not certain how much of {name} is free to sell. Sell it at Schwab."
    return None if put_back else _clock_problem(facts)


def unsellable(facts, name):
    """Why nothing of this instrument could be sold on this read, whatever is held of it, or None."""
    if facts.positions is None or facts.orders is None:
        return f"Schwab's positions and orders could not be read just now. {facts.message}".strip()
    return _doubt(facts, name) or _unlisted(facts, name)


def _unlisted(facts, name):
    return _unstated(name) if _working_sells(_claims(facts), name) is None else None


def _unstated(name):
    return (f"Schwab does not say how much of {name} is free to sell: a holding or an open order there has no quantity or no symbol. "
            "Sell it at Schwab.")


def _exit_gates(review, account, order, facts, hidden, now, put_back, protection_fill=0):
    """An exit only has to sell what is held and free: no switch, limit or balance may keep a position open."""
    name = order["instrument"]
    if facts.positions is not None and facts.orders is not None:
        long, short = _held(facts.positions, name) or (Decimal(0), Decimal(0))
        free = _free_to_sell(facts, account["id"], name, hidden, now, put_back)
        certain, seconds = _certain(facts, account["id"], name, long, now)
        if protection_fill and free is not None and not short:
            protection_fill = Decimal(protection_fill)
            working = _working_sells(_claims(facts), name)
            waiting = sum(row["reserved_quantity"] for row in hidden if row["instrument"] == name)
            free = max(free, protection_fill - working - waiting)
            long, certain = max(long, protection_fill), max(certain, protection_fill)
        if problem := _doubt(facts, name, put_back) or _unlisted(facts, name) or (_unstated(name) if free is None else None):
            review.gate("held", False, "", problem)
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


def _entry_gates(review, db, account, order, facts, now, ledger, hidden, market_buy, loss):
    gate, name, (underlying, expiry) = review.gate, order["instrument"], _option(order)
    limits, balances, cost = limits_of(db, account["id"]), facts.balances, None
    if review.value is not None:
        cost = review.value + review.fees
    gate("account_type", account["execution"] == "locked" and facts.account_type in ("cash", "margin"),
         "This is a taxable cash or margin account.", untradable(account) or "Schwab does not report this as a cash or margin "
                                                                              "account.")
    unknown = [row for row in ledger if row["state"] == "unknown" and row["role"] == "entry"]
    gate("unknown_orders", not unknown, "No earlier order is unresolved.",
         "An earlier buy order has an unknown outcome. Resolve it first.")
    gate("limits", limits is not None, "Limits are set.", "Set this account's limits first.")
    if limits and cost is not None:
        most = Decimal(limits["max_order_notional"])
        gate("order_size", review.value <= most, f"Within ${_money(most)} per order.", f"Above the limit of ${_money(most)} per order.")
        if order["order_type"] == "market" or market_buy:
            most = Decimal(limits["max_market_notional"])
            gate("market_size", review.value <= most, f"Within ${_money(most)} per market order.",
                 f"Above the limit of ${_money(most)} per market order.")
    gate("regular_hours", _regular_hours(now), "The market is open.", "Buy orders are available during regular hours only.")
    _quote_gates(review, order, facts, now)
    if expiry:
        gate("options", bool(limits and limits["options_allowed"]) and _options_approved(facts.options_level),
             "Options are allowed.", "Options are switched off in this account's limits, or Schwab has not approved them.")
        if facts.options_level is None:
            review.warnings.append("Options approval is unstated. Check that Schwab has approved this account for options; "
                                   "Schwab can refuse the order.")
        multipliers = list((facts.quote or {}).get("option_multipliers", ()))
        multipliers += [row.multiplier for row in facts.positions or () if row.symbol == name]
        multipliers += [leg.multiplier for item in facts.orders or () for leg in _legs(item) if leg.symbol == name]
        gate("option_multiplier", all(value is None or risk._dec(value) == 100 for value in multipliers),
             "No non-standard contract multiplier was reported.", "Only options with a standard multiplier of 100 can be bought.")
        today = now.astimezone(EASTERN).date()
        cutoff = close_before(expiry)
        if expiry == today:
            bounds = session_bounds(today)
            if not bounds or now < bounds[0]:
                problems = ["0DTE entries require a regular trading session."]
            else:
                problems = ["This 0DTE contract has reached the end of its trading session."] if now >= bounds[1] else []
        else:
            problems = [reject.message for reject in risk.expiry_gate(expiry, now)]
        gate("expiry", not problems, "The contract has not expired.", " ".join(problems))
        if expiry == today:
            review.warnings.append(f"This 0DTE contract expires at End of Day (EoD). Manage it before expiration; "
                                   f"the suggested exit is {cutoff:%H:%M} ET.")
    _money_gates(review, order, facts, limits, hidden, underlying, cost,
                 buy_costs=_buy_costs(account["id"], facts, now), loss=loss)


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


def _loss_latches(path):
    return Path(path).with_name(f"{Path(path).stem}.live-daily-loss.json")


def _daily_loss(path, account, now, *, facts=None, limits=None):
    """Latch a confirmed loss for this account and Eastern session, including across restarts."""
    session = now.astimezone(EASTERN).date().isoformat()
    with _loss_lock:
        target = _loss_latches(path)
        key = str(target), account
        try:
            try:
                saved = json.loads(target.read_text(encoding="utf-8"))
            except FileNotFoundError:
                saved = {}
            existing = saved.get(account, {})
            if existing.get("session") == session:
                _loss_pending.pop(key, None)
                return existing["reason"] or "The daily loss limit is latched for this session."
            entry = _loss_pending.get(key, {})
            if entry.get("session") == session and facts is None:
                return entry["reason"]
            if entry.get("session") != session:
                _loss_pending.pop(key, None)
                if not (facts and limits and facts.balances and facts.balances.start_equity):
                    return None
                pnl, most = _day_pnl(facts), Decimal(limits["daily_loss_pct"])
                if pnl is None or pnl > -facts.balances.start_equity * most / 100:
                    return None
                entry = {"session": session, "reason": f"Today's loss has reached the limit of {most}%. Buying is stopped for this session."}
                _loss_pending[key] = entry
            active = {key: row for key, row in saved.items() if row.get("session", "") >= session}
            active[account] = entry
            schwab.write_token_file(target, active)
            _loss_pending.pop(key, None)
            return entry["reason"]
        except (OSError, ValueError, AttributeError, KeyError, TypeError) as error:
            log.error("The LIVE daily loss latch could not be checked or saved (%s).", type(error).__name__)
            return "The daily loss latch cannot be verified. Buying is blocked."


async def _refresh_daily_loss(path, account, facts):
    def check():
        with _reading(path) as db:
            limits = limits_of(db, account["id"])
            loss = _daily_loss(path, account["id"], _now(), facts=facts, limits=limits)
            if not loss or not execution_unlocked():
                return loss, False
            orders = facts.orders or ()
            ledger = _bound(db, orders)
            roles = _roles(orders, facts.positions, ledger)
            cancel = any(_is_open(order) and order.broker_order_id and roles[id(order)] == "entry" for order in orders)
            cancel |= any(row["role"] == "entry" and _order_id(row["id"])
                          for row in _hidden(_open_rows(db, account["id"]), facts))
            return loss, cancel

    loss, cancel = await asyncio.to_thread(check)
    key, now = (str(path), account["id"]), _now()
    last = _loss_cancel_at.get(key)
    if cancel and (last is None or abs(now - last) >= LOSS_CANCEL_INTERVAL):
        _loss_cancel_at[key] = now
        try:
            await _cancel_orders(path, account, role="entry", starting_facts=facts)
        except Exception as error:
            log.error("Entry cancellation after a LIVE daily loss failed (%s).", type(error).__name__)
    return loss


async def watch_daily_loss(path):
    """Check accounts with resting entries even when no owner has the Orders page open."""
    if not execution_unlocked() or not _regular_hours(_now()):
        return

    def accounts():
        with _reading(path) as db:
            return db.execute(f"""SELECT a.*, b.connected_at AS generation FROM live_accounts a
                                  JOIN live_execution_state s ON s.account=a.id AND s.activated_at IS NOT NULL
                                  JOIN broker_bindings b ON b.provider=a.provider AND b.token_owner=a.profile
                                        AND b.connected_at=s.generation
                                  WHERE a.provider='schwab' AND a.kind='broker' AND a.status='active'
                                  AND EXISTS (SELECT 1 FROM live_order_intents i INDEXED BY live_intents_open
                                              WHERE i.account=a.id AND i.role='entry' AND i.state NOT IN {_FINAL}
                                              AND i.state<>'prepared' AND i.session NOT LIKE 'run:%')""").fetchall()

    for account in await asyncio.to_thread(accounts):
        facts = await _snapshot(account, owner=False)
        await _refresh_daily_loss(path, account, facts)


def _exposure(facts, hidden, buy_costs=None):
    """{underlying: dollars} of all positions and open buy orders, or None when one of them has no usable value: a price or a
    quantity of zero or less (a credit) must never lower what the others add up to, and the price of an order with several
    legs does not say what it risks."""
    totals = dict(buy_costs or {})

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


def _money_gates(review, order, facts, limits, hidden, underlying, cost, *, buy_costs, loss):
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
    if buy_costs is not None:
        reserved += sum(buy_costs.values())
    power = balances.buying_power
    if order["asset_type"] == "option" and facts.account_type != "cash":
        power = balances.option_buying_power
    gate("buying_power", power is not None and cost + reserved <= power + facts.replacement_credit, "Buying power covers the order.",
         "Buying power is not stated." if power is None else "Buying power does not cover the order.")
    if facts.account_type != "margin":
        settled = balances.settled_cash
        gate("settled_cash", settled is not None and cost + reserved <= settled, "Settled cash covers the order.",
             "Settled cash cannot be read for this cash account, so buying is blocked." if settled is None
             else "Settled cash does not cover the order.")
    exposure = (_exposure(facts, hidden, buy_costs) if buy_costs is not None and facts.positions is not None
                and facts.orders is not None else None)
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
        gate("daily_loss", not loss and pnl is not None and pnl > -(balances.start_equity or 0) * most / 100,
             f"Today's result is above the loss limit of {most}%.",
             loss or ("Today's profit or loss cannot be computed, so buying is blocked." if pnl is None
                      else f"Today's loss has reached the limit of {most}%."))


# ------------------------------------------------------------------------------- prepare

def _replacement_ref(row):
    batch = row["batch"]
    return batch[4:] if batch and batch.startswith("rep:") else None


def _payload_hash(account, order, batch=None):
    """Of the broker's order and where it goes. The confirmation has to repeat it."""
    terms = [account["id"], account["generation"], _schwab_orders.order_json(order)]
    if batch and batch.startswith("rep:"):
        terms.append(batch)
    text = json.dumps(terms, sort_keys=True)
    return sha256(text.encode()).hexdigest()


def _save_intent(db, profile, session, account, order, review, typed, now, batch=None, *, intent=None,
                 reason="Prepared for the owner's confirmation."):
    entry, moment = order["role"] == "entry", stamp(now)
    row = dict(id=intent or uuid4().hex, profile=profile, account=account["id"], generation=account["generation"], session=session,
               batch=batch, **order, payload_hash=_payload_hash(account, order, batch), idempotency_key=uuid4().hex,
               reserved_amount=_text(review.value * (MARKET_CUSHION if order["order_type"] == "market" else 1) + review.fees)
               if entry else "0",
               reserved_quantity=0 if entry else order["quantity"], typed_text=typed,
               consent_expires_at=stamp(now + timedelta(seconds=CONSENT_SECONDS)), created_at=moment, updated_at=moment)
    db.execute(f"INSERT INTO live_order_intents ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    _event(db, row["id"], None, "prepared", reason)
    return row


async def prepare(path, profile, session, account, order, hand_over=None):
    """The review of a ticket. Only an order that passes every check gets an id to confirm, and it replaces any other
    unconfirmed order of the account, so a changed ticket leaves no consent behind."""
    row = await asyncio.to_thread(_load, path, profile, account)
    handed = await asyncio.to_thread(release_lot, path, account, order, hand_over)
    with and_says(handed):
        return {**await _review(path, profile, session, row, order), **handed}


def _replace_target(facts, ref, row=None):
    target = next((item for item in facts.orders or () if item.ref == ref), None)
    if (not facts.orders_complete or target is None or target.outcome != "working" or not target.broker_order_id or not target.entered_at
            or target.legs or target.group or not target.symbol or target.asset_type not in ("equity", "option")
            or target.filled is None or target.remaining is None or target.remaining <= 0
            or target.side not in ("BUY", "SELL", "BUY_TO_OPEN", "SELL_TO_CLOSE")):
        raise HTTPException(409, "Only an open, single-leg Schwab order can be modified.")
    if row is not None and (target.symbol != row["instrument"] or target.asset_type != row["asset_type"]
                            or target.side != _schwab_orders.INSTRUCTIONS[row["asset_type"], row["side"]]):
        raise HTTPException(409, "The Schwab order changed. Prepare the modification again.")
    return target


def _replace_reason(target, market_buy):
    method = "capped marketable limit" if market_buy else "single-leg order"
    return f"Prepared modification as a {method}. Replaced order filled {_text(target.filled)}."


def _replacement_facts(facts, target):
    credit = Decimal(0)
    if target.side in BUYS and target.limit_price and target.limit_price > 0:
        credit = target.remaining * target.limit_price * _units(_legs(target)[0])
    return replace(facts, excluded_refs=frozenset({target.ref}), replacement_credit=credit)


async def prepare_modify(path, profile, session, account, ref, quantity, order_type, limit_price, stop_price, time_in_force,
                         hand_over=None):
    row = await asyncio.to_thread(_load, path, profile, account)
    _refresh_order_windows(row)
    facts = await _facts(row)
    target = _replace_target(facts, ref)
    try:
        side = "buy" if target.side in BUYS else "sell"
        order = ticket(side, target.symbol, quantity, order_type, limit_price, stop_price, time_in_force, "normal", None)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    _replace_target(facts, ref, order)
    handed = await asyncio.to_thread(release_lot, path, account, order, hand_over)
    with and_says(handed):
        return {**await _review(path, profile, session, row, order, replace_ref=ref), **handed}


def _capped_limit(db, account, order, facts, now):
    quote, balances, quantity = facts.quote or {}, facts.balances, order["quantity"]
    ask = risk._dec(quote.get("ask"))
    if not ask or ask <= 0 or risk.check_quote_age(quote, now)[0] or not balances or not balances.equity:
        return order
    limits = limits_of(db, account["id"])
    if limits is None:
        return order
    hidden = _hidden([row for row in _open_rows(db, account["id"]) if row["broker_ref"] not in facts.excluded_refs], facts)
    recent = _buy_costs(account["id"], facts, now)
    exposure = _exposure(facts, hidden, recent)
    if recent is None or exposure is None:
        return order
    reserved = sum(Decimal(row["reserved_amount"]) for row in hidden if row["role"] == "entry") + sum(recent.values())
    power = balances.buying_power or Decimal(0)
    power += facts.replacement_credit
    if facts.account_type != "margin":
        power = min(power, balances.settled_cash or Decimal(0))
    equity = balances.equity
    cap = min(Decimal(limits["max_order_notional"]), Decimal(limits["max_market_notional"]), power - reserved,
              equity * Decimal(limits["max_position_pct"]) / 100 - exposure.get(order["instrument"], 0),
              equity * MAX_EXPOSURE_PCT / 100 - sum(exposure.values())) / quantity
    price = min(ask * MARKET_CUSHION, cap)
    price = price.quantize(Decimal("0.01") if price >= 1 else Decimal("0.0001"), rounding=ROUND_FLOOR)
    return {**order, "order_type": "limit", "limit_price": _text(price, 4)} if price >= ask else order


async def _review(path, profile, session, row, order, *, replace_ref=None):
    account = row["id"]
    facts = await _facts(row, order)
    await asyncio.to_thread(_sync, path, row, facts)
    loss = await _refresh_daily_loss(path, row, facts) if order["role"] == "entry" else None
    if replace_ref:
        target = _replace_target(facts, replace_ref, order)
        facts = _replacement_facts(facts, target)
    market_buy = order["role"] == "entry" and order["order_type"] == "market"
    if market_buy and order["asset_type"] == "option":
        raise HTTPException(422, "Use a limit order to buy options.")
    batch = f"rep:{replace_ref}" if replace_ref else "market" if market_buy else None
    prepared_reason = _replace_reason(target, market_buy) if replace_ref else "Prepared for the owner's confirmation."

    def check():
        with _reading(path) as db:
            now = _now()
            chosen = _capped_limit(db, row, order, facts, now) if market_buy else order
            closed = [lock for lock in _locks(path, db, row, chosen["role"]) if not lock["open"]]
            review = _evaluate(db, row, chosen, facts, now, market_buy=market_buy, loss=loss)
            if market_buy and chosen["order_type"] == "limit":
                review.warnings.append(f"This market buy will be sent as a marketable limit capped at ${chosen['limit_price']} per share.")
            elif market_buy and not review.failed:
                review.gate("market_cap", False, "", "The account limits cannot cover a marketable limit at the current ask.")
            return chosen, review, closed
    order, review, closed = await asyncio.to_thread(check)
    notice = None
    if review.failed:
        pass
    elif closed:
        notice = "Only local checks ran. Schwab's own preview is not available while live execution is locked."
    elif replace_ref:
        notice = "Schwab validates the replacement when you confirm it."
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
            return _save_intent(db, profile, session, row, order, review, typed, _now(), batch=batch, reason=prepared_reason), typed
    intent, typed = await asyncio.to_thread(save)
    sign = 1 if order["role"] == "entry" else -1
    return dict(
        intent=intent and intent["id"], consent=intent and intent["payload_hash"], can_confirm=intent is not None,
        expires_at=intent and intent["consent_expires_at"], confirm_text=typed, order=order, description=_describe(order),
        gates=review.gates, warnings=review.warnings, notice=notice, locks=closed,
        **({"replaces_ref": replace_ref} if replace_ref else {}),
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
        _require_accepting_claims()
        _require_locks(path, db, account, row["role"])
        _check_consent(row, session, consent, typed, batch)
        if now >= _deadline(row):
            lapsed = "The confirmation expired."
        elif row["generation"] != account["generation"]:
            lapsed = "The brokerage was connected again."
        elif row["payload_hash"] != _payload_hash(account, row, row["batch"]):
            lapsed = "The order does not match what was reviewed."
        elif row["role"] == "entry" and row["order_type"] == "market":
            lapsed = "A market buy needs a capped limit."
        elif (lot := lot_of(db, account["id"])) and lot["symbol"] == _option(row)[0]:
            lapsed = f"Live automation manages {lot['symbol']} in this account now."
        if lapsed:
            _move(db, row, "void", lapsed)
        else:
            _settle_orphans(db, account["id"])
            if _unfinished(db, "dispatching", "account=?", (account["id"],)):
                raise HTTPException(409, "Another order of this account is being sent. Wait for its answer.")
            if _ended_unseen(db, account["id"], facts):
                raise HTTPException(409, "Another order of this account has just ended. Confirm again.")
            replaced, market_buy = None, row["batch"] == "market"
            if ref := _replacement_ref(row):
                if any(item["id"] != intent and _replacement_ref(item) == ref and item["state"] != "prepared"
                       for item in _open_rows(db, account["id"])):
                    raise HTTPException(409, "An earlier modification of this order is still unresolved.")
                replaced = _replace_target(facts, ref, row)
                prepared = db.execute("SELECT reason FROM live_order_events WHERE intent=? AND from_state IS NULL", (intent,)).fetchone()
                market_buy = bool(prepared and prepared["reason"] == _replace_reason(replaced, True))
                if not prepared or prepared["reason"] != _replace_reason(replaced, market_buy):
                    raise HTTPException(409, "The Schwab order filled further since the review. Prepare the modification again.")
                facts = _replacement_facts(facts, replaced)
            loss = _daily_loss(path, account["id"], now) if row["role"] == "entry" else None
            review = _evaluate(db, account, row, facts, now, own=row["id"], market_buy=bool(market_buy), loss=loss)
            ask = risk._dec((facts.quote or {}).get("ask"))
            if market_buy and ask is not None and ask > Decimal(row["limit_price"]):
                lapsed = "The order's value changed since the review. The ask is above the reviewed cap."
                _move(db, row, "void", lapsed)
            elif review.failed:
                raise HTTPException(409, dict(message="The order no longer passes every check. " + " ".join(review.failed),
                                              gates=review.gates))
            else:
                equity = facts.balances.equity if facts.balances else None
                grown = row["role"] == "entry" and review.value + review.fees > Decimal(row["reserved_amount"])
                if not batch and (grown or (row["typed_text"] is None and _typed(row, review, equity))):
                    lapsed = "The order's value changed since the review."
                    _move(db, row, "void", lapsed)
                else:
                    _move(db, row, "dispatching", "Confirmed by the owner.", dispatched_at=stamp(now),
                          confirmed_at=row["confirmed_at"] or stamp(now))
                    row = dict(_intent(db, profile, intent), dispatch_epoch=_state(db, account["id"])["epoch"],
                               replacement_target=replaced)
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


def _deadline(row):
    """Until when a prepared order can be sent. A confirmed liquidation has longer, because its orders go one by one."""
    return datetime.fromisoformat(row["consent_expires_at"]) + timedelta(seconds=LIQUIDATE_SECONDS if row["confirmed_at"] else 0)


def _check_consent(row, session, consent, typed, batch=False):
    if row["session"] != session:
        raise HTTPException(409, "This order was prepared in another session. Prepare it again.")
    if batch:       # the whole liquidation was typed and confirmed at once
        if row["confirmed_at"] is None:
            raise HTTPException(409, "This liquidation was not confirmed.")
        return
    if row["batch"] not in (None, "market") and not _replacement_ref(row):
        raise HTTPException(409, "This order belongs to a liquidation. Confirm that instead.")
    if consent != row["payload_hash"]:
        raise HTTPException(409, "This is not the order that was reviewed. Prepare it again.")
    if row["typed_text"] and words(typed) != row["typed_text"]:
        raise HTTPException(422, f"Type {row['typed_text']} to confirm this order.")


def words(text):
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


async def _admit(path, profile, session, account, row, consent=None, typed=None, *, batch=False, facts=None):
    """Claim an order against fresh facts and send it. From before the claim until its answer is saved the order counts as
    being sent, and it runs to that end even when the request that asked for it goes away."""
    _require_accepting_claims()
    if facts is None or _now() - facts.begun > REQUEST_TIME:
        if _replacement_ref(row):
            _refresh_order_windows(account)
        facts = await _facts(account, row)
        await asyncio.to_thread(_sync, path, account, facts)
    if row["role"] == "entry":
        await _refresh_daily_loss(path, account, facts)

    await _to_the_end(path, row["id"], partial(_claim, path, profile, session, row["id"], consent, typed, facts, batch=batch))


async def _to_the_end(path, intent, claim):
    _require_accepting_claims()

    async def run():
        _sending[intent] += 1
        try:
            account, row, claimed = await asyncio.to_thread(claim)
            if claimed:
                await _send(path, account, row)
        finally:
            _sending[intent] -= 1
            if not _sending[intent]:
                del _sending[intent]
    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    await asyncio.shield(task)


def _dispatch_problem(path, row):
    """Recheck dispatch authorization after the transport has acquired its token and rate slot."""
    entry = row["role"] == "entry"
    try:
        with _reading(path) as db:
            account = _account(db, row["profile"], row["account"])
            locks = _locks(path, db, account, row["role"])
            if not all(lock["open"] for lock in locks):
                return " ".join(lock["detail"] for lock in locks if not lock["open"])
            if account["generation"] != row["generation"] or (entry and _state(db, account["id"])["epoch"] != row["dispatch_epoch"]):
                return "The connection or activation changed before dispatch."
            if entry and (loss := _daily_loss(path, account["id"], _now())):
                return loss
            if row["session"].startswith("run:"):
                run = db.execute("SELECT * FROM live_automation_runs WHERE id=?", (row["session"][4:],)).fetchone()
                if run is None:
                    return "The live automation run is no longer available."
                purpose = row["dispatch_purpose"]
                proof = row["dispatch_evidence"](db, run, _now()) if entry else None
                locks = run_locks(path, db, account, run, proof, entry=entry, selling=purpose == "exit")
                if row.get("restore_stop"):
                    locks = [lock for lock in locks if lock["id"] not in ("automation_setting", "lease")]
                if not all(lock["open"] for lock in locks):
                    return " ".join(lock["detail"] for lock in locks if not lock["open"])
                if entry and not timedelta(0) <= _now() - datetime.fromisoformat(row["signal_ended"]) <= SIGNAL_AGE:
                    return "The candle of this decision is too old."
    except (sqlite3.Error, HTTPException):
        return "LIVE dispatch authorization could not be verified."
    return None


async def _send(path, account, row):
    service, ref = get_service(), None
    if not await asyncio.to_thread(_note_ledger, path) and row["role"] == "entry":
        receipt = _schwab_orders.Receipt("unsent", f"Nothing was bought: Bullward could not note this order in {_ledger(path).name}.")
    else:
        try:
            transport = _transport(account)
            fingerprint, payload = account["fingerprint"], _schwab_orders.order_json(row)
            preflight = partial(_dispatch_problem, path, row)
            if target := row.get("replacement_target"):
                receipt = await transport.replace(fingerprint, target.broker_order_id, payload, preflight_check=preflight)
            else:
                receipt = await transport.place(fingerprint, payload, preflight_check=preflight)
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

    def risk_stop():
        with _reading(path) as db:
            return kill_reason(db) or _daily_loss(path, account["id"], _now())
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
        if row.get("replacement_target") and receipt.outcome == "accepted" and receipt.order_id:
            if await _check_replaced_fill(path, account, row, receipt.order_id):
                return
        if row["role"] == "entry" and receipt.order_id and (stop := await asyncio.to_thread(risk_stop)):
            await _cancel_sent(path, account, row, receipt.order_id, stop)
    except Exception as error:          # the order's own outcome is recorded; the owner sees it as open
        log.error("An entry sent during a kill could not be cancelled (%s).", type(error).__name__)


async def _check_replaced_fill(path, account, row, replacement_id):
    target = row["replacement_target"]
    adapter = get_service().adapters[account["provider"]]
    old = None
    for attempt in range(FOLLOW_READS):
        if attempt:
            await asyncio.sleep(FOLLOW_SECONDS)
        try:
            old = await adapter.reviewed_order(account["fingerprint"], target.broker_order_id, target.entered_at)
        except Exception as error:
            log.warning("The original Schwab order could not be checked after replacement (%s).", type(error).__name__)
            old = None
        if old is None and adapter.older_order(target, _now()):
            _refresh_order_windows(account)
        if old and ((old.outcome == "known" and old.filled == target.filled)
                    or (old.filled is not None and old.filled > target.filled)):
            break

    if old and old.outcome == "known" and old.filled == target.filled:
        return False

    proven_increase = bool(old and old.filled is not None and old.filled > target.filled)
    protective = row["role"] == "exit" and "STOP" in (row["order_type"] or "").upper()
    if proven_increase:
        detail = "The original order filled further during replacement."
        reason = f"{REPLACE_ALERT} {detail}"
        extra = " Remaining shares have no stop at Schwab." if protective else ""
        try:
            await _cancel_sent(path, account, row, replacement_id, reason)
        except Exception as error:
            log.error("The replacement safety cancellation could not be confirmed (%s).", type(error).__name__)
        finally:
            def record_alert():
                with transaction(path) as db:
                    current = _intent(db, row["profile"], row["id"])
                    _event(db, row["id"], current["state"], current["state"],
                           f"{reason}{extra} Check the fills and replacement at Schwab before trading this instrument again.")
            await asyncio.to_thread(record_alert)
        return True

    reason = (f"{REPLACE_ALERT} The original order's final fill could not be verified after replacement. "
              "The replacement was left open; check the fills and replacement at Schwab before trading this instrument again.")

    def record_unverified():
        with transaction(path) as db:
            current = _intent(db, row["profile"], row["id"])
            _event(db, row["id"], current["state"], current["state"], reason)
    await asyncio.to_thread(record_unverified)
    return False


def _remember_id(intent, order_id):
    """Schwab's own id of an order it just took, so that it can be cancelled before Schwab lists it. Never saved or logged."""
    _order_ids[intent] = order_id, _now()


def _order_id(intent):
    order_id, at = _order_ids.get(intent, (None, None))
    return order_id if order_id and _now() - at < MATCH_WINDOW else None


async def _cancel_sent(path, account, row, order_id, reason):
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
                    _event(db, row["id"], state, state, f"{reason} Schwab has not confirmed that this order was cancelled. "
                                                        "Cancel it at Schwab.")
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
        if (state == "filled" and filled == row["quantity"] and row["role"] == "exit"
                and len(row["batch"] or "") == 32 and row["confirmed_at"]):
            db.execute("""UPDATE live_automation_lots SET left_behind=NULL WHERE account=? AND symbol=? AND left_behind IS NOT NULL
                          AND remaining<=?""", (row["account"], row["instrument"], row["quantity"]))


def _matches(row, order: Order, *, require_ref=True):
    """Whether an order at Schwab can be this one, whose answer was lost: the same order, entered around its dispatch."""
    wanted = _schwab_orders.order_json(row)
    sent = datetime.fromisoformat(row["dispatched_at"])
    return ((order.ref is not None or not require_ref) and (not order.ref or order.ref != _replacement_ref(row))
            and not order.legs and order.symbol == row["instrument"]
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
    try:
        _still_held(path, account, facts)
    except Exception as error:      # it is for the display only: neither an order nor the kill switch may fail with it
        log.error("The positions that automation made could not be brought up to date (%s).", type(error).__name__)
    with _reading(path) as db:
        own = _bound(db, [order for order in facts.orders or () if (order.side or "").upper() not in BUYS])
    _learn(account["id"], facts, own)
    return missing


def _settle_all(path, account, facts, last):
    """Match lost orders and pick up late fill corrections from the broker."""
    orders = {order.ref: order for order in facts.orders or () if order.ref}
    local = facts.begun.astimezone(EASTERN)
    session = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    cutoff = stamp(min(session, facts.begun - RECENTLY_SENT))
    with _reading(path) as db:
        corrections = [row["id"] for row in _bound(db, orders.values()).values()
                       if row["account"] == account["id"] and row["state"] in ("cancelled", "expired", "filled")
                       and row["released_at"] >= cutoff and _terminal_fill(row, orders[row["broker_ref"]])]
        if not corrections and not _open_rows(db, account["id"]):
            return False
    with transaction(path) as db:
        _settle_orphans(db, account["id"])
        for intent in corrections:
            row = db.execute("SELECT * FROM live_order_intents WHERE id=?", (intent,)).fetchone()
            if facts.begun >= datetime.fromisoformat(row["updated_at"]) and (values := _terminal_fill(row, orders[row["broker_ref"]])):
                db.execute("UPDATE live_order_intents SET filled_quantity=?, average_price=?, updated_at=? WHERE id=?",
                           (*values, stamp(_now()), intent))
                _event(db, intent, row["state"], row["state"], "Schwab supplied a late fill correction.")
        missing = False
        rows = _open_rows(db, account["id"])
        for row in rows:
            if row["broker_ref"] in orders:
                if facts.begun >= datetime.fromisoformat(row["updated_at"]):
                    _settle(db, row, orders[row["broker_ref"]])
            elif row["broker_ref"] and row["state"] != "unknown" and facts.orders_complete and _outlived(account, row, facts.begun):
                missing = True
                if last:
                    _move(db, row, "unknown", "Schwab no longer lists this order. Look for it at Schwab, then state how much was filled.")
        found = _candidates(db, account, facts.orders) if facts.orders_complete and facts.orders is not None else {}
        wanted = [order.ref for options in found.values() for order in options]
        for row in rows:
            intent = row["id"]
            options = found.get(intent, [])
            if len(options) == 1 and wanted.count(options[0].ref) == 1:
                _settle(db, row, options[0], "Found in Schwab's order list.", broker_ref=options[0].ref)
            _check_missing_exit(db, path, account, facts, row, options)
        return missing


def _terminal_fill(row, order):
    filled, before = order.filled, Decimal(row["filled_quantity"] or 0)
    if order.outcome != "known" or filled is None or not before <= filled <= row["quantity"]:
        return None
    price = _text(order.average_fill_price) if order.average_fill_price is not None else row["average_price"]
    if filled > before or (filled and row["average_price"] is None and price is not None):
        return _text(filled), price
    return None


def _check_missing_exit(db, path, account, facts, row, candidates):
    key = str(path), row["id"]
    if (account["provider"] != "schwab" or row["state"] != "unknown" or row["role"] != "exit" or row["broker_ref"]
            or _replacement_ref(row) or candidates or not facts.orders_complete or facts.orders is None or _clock_problem(facts)
            or facts.begun < datetime.fromisoformat(row["dispatched_at"]) + MATCH_WINDOW
            or facts.begun - datetime.fromisoformat(row["dispatched_at"]) >=
            timedelta(days=get_service().adapters[account["provider"]].order_days) - MATCH_WINDOW
            or any(not order.ref and _matches(row, order, require_ref=False) for order in facts.orders or ())
            or Decimal(row["filled_quantity"] or 0) != 0):
        _missing_exits.pop(key, None)
        return
    sent = datetime.fromisoformat(row["dispatched_at"])
    sells = [order for order in facts.orders if (order.entered_at is None or order.entered_at >= sent - CLOCK_SLACK)
             and any(leg.symbol == row["instrument"] for leg in _sells(order))]
    bound = _bound(db, sells)
    if any(order.ref not in bound for order in sells):
        _missing_exits.pop(key, None)
        return
    if before := _missing_exits.get(key):
        if facts.begun - before >= MISSING_EXIT_READ_GAP:
            _move(db, row, "rejected", MISSING_EXIT_REASON, filled_quantity="0")
            del _missing_exits[key]
    else:
        _missing_exits[key] = facts.begun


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


def _refresh_order_windows(account):
    get_service().refresh_order_windows(account["provider"], (account["fingerprint"],))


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
    facts = await _read(path, row)
    if row["provider"] == "schwab" and await _refresh_daily_loss(path, row, facts):
        facts = await _read(path, row)
    return await _orders_view(path, row, facts)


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
            if words(typed) != _resolve_text(row):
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
    return bool(untradable(account)) and _state(db, account["id"]) is None


def _cancel_allowed(path, account):
    with _reading(path) as db:
        if _read_only(db, account):
            raise HTTPException(409, "This account is read-only here. Cancel at Schwab.")
        _require_locks(path, db, role="cancel", done="Nothing was cancelled. Cancel at Schwab.")


async def _cancel_orders(path, account, *, role=None, ref=None, refs=None, preserve_stops=False, starting_facts=None):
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
                       and role in (None, row["role"]) and ref in (None, row["broker_ref"])
                       and (refs is None or row["broker_ref"] in refs)]
            chosen = [(order, ledger[order.ref]["id"] if order.ref in ledger else None) for order in orders
                      if _is_open(order) and ref in (None, order.ref) and (refs is None or order.ref in refs)
                      and role in (None, roles[id(order)])
                      and not (preserve_stops and _liquidation_protection(order))]
            return chosen + [(_stand_in(row), row["id"]) for row in missing if _order_id(row["id"])], missing
    if starting_facts is None or _now() - starting_facts.begun > REQUEST_TIME:
        _refresh_order_windows(account)
        starting_facts = None
    transport, results, asked, facts, missing = _transport(account), {}, set(), None, []
    reader = get_service().adapters[account["provider"]]
    for attempt in range(FOLLOW_READS):
        if attempt:
            await asyncio.sleep(FOLLOW_SECONDS)
        latest = starting_facts if attempt == 0 and starting_facts is not None else await _read(path, account, patient=False)
        chosen, missing = await asyncio.to_thread(pick, latest.orders or (), latest.positions)
        for order, own in chosen:
            key = order.broker_order_id or (order.symbol, order.side, order.quantity, order.limit_price, order.entered_at)
            if key in asked:
                continue
            try:
                receipt = await transport.cancel(account["fingerprint"], order.broker_order_id)
            except Exception as error:
                receipt = _schwab_orders.Receipt("unknown", f"The cancel request failed ({type(error).__name__}).")
            if receipt.outcome in ("accepted", "unknown"):
                asked.add(key)
            results[key] = order, receipt, own
            if own:
                try:
                    await asyncio.to_thread(_note_cancel, path, own, receipt)
                except sqlite3.Error as error:
                    log.error("The LIVE cancel note could not be saved (%s).", type(error).__name__)
        if latest.orders is None:
            facts = facts or latest
            continue
        facts = latest
        retry = any(receipt.outcome not in ("accepted", "unknown") for _, receipt, _ in results.values())
        if not retry and not any(row["broker_ref"] or _order_id(row["id"]) for row in missing if _order_id(row["id"]) not in asked):
            break
    if facts.orders is None:
        raise HTTPException(503, f"Schwab's orders could not be read. Cancel at Schwab. {facts.message}".strip())
    get_service().invalidate(account["provider"], account["fingerprint"])
    results = list(results.values())
    older = {order.broker_order_id: order for order, _, _ in results if order.broker_order_id and order.entered_at
             and getattr(reader, "older_order", lambda order, at: False)(order, facts.begun)}
    for attempt in range(FOLLOW_READS if results else 0):
        if attempt:
            await asyncio.sleep(FOLLOW_SECONDS)
        if len(older) >= 3:
            _refresh_order_windows(account)
        else:
            for key, order in older.items():
                try:
                    await reader.reviewed_order(account["fingerprint"], key, order.entered_at)
                except Exception as error:
                    log.warning("An older Schwab cancellation could not be checked (%s).", type(error).__name__)
        facts = await _read(path, account, patient=False)
        now = {order.broker_order_id: order for order in facts.orders or () if order.broker_order_id}
        older = {key: order for key, order in older.items() if key not in now or _is_open(now[key])}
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
        if role is None:
            take_over(db, account["id"], "The owner cancelled every open order.", stop_goes=True)
        _void(db, "account=? AND role=coalesce(?, role)", (account["id"], role), "Open orders were cancelled.")


CANCEL_ALL = "CANCEL ALL"


async def cancel_all(path, profile, account, typed):
    """Every open order. Without the typed words it only says which protective orders would go too."""
    row = await asyncio.to_thread(_load, path, profile, account)
    if words(typed) != CANCEL_ALL:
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

def phrase(words, account):
    digits = account["mask"][-4:]
    return f"{words} {digits}" if digits.isdecimal() else words


async def prepare_liquidation(path, profile, session, account):
    """One market sell for each long holding, to be confirmed together. Nothing is sent or cancelled yet."""
    row = await asyncio.to_thread(_load, path, profile, account)
    _refresh_order_windows(row)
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
            if _grouped_liquidation_exit(facts, name):
                raise ValueError("A grouped or multi-leg closing order can sell this holding. Review the group at Schwab.")
            order = ticket("sell", name, quantity, "market", None, None, "day", "normal", None)
            if quantity:
                items.append((order, value))
            if certain < long:
                skipped.append(dict(instrument=name, quantity=_text(long - quantity), reason=_wait_text(long - certain, seconds)))
            elif long != quantity:
                skipped.append(dict(instrument=name, quantity=_text(long - quantity), reason="Sell the fraction at Schwab."))
        except ValueError as error:
            skipped.append(dict(instrument=name, quantity=held and _text(long or short), reason=str(error)))
    typed = phrase("LIQUIDATE", row)

    def save():
        with transaction(path) as db:
            _void(db, "account=?", (account,), "The owner prepared a liquidation.")
            saved = [_save_intent(db, profile, session, row, order, _Review(), typed, now, batch) for order, _ in items]
            closed = [lock for lock in _locks(path, db, row, "exit") if not lock["open"]]
            return saved, closed, _bound(db, facts.orders)
    saved, closed, ledger = await asyncio.to_thread(save)
    roles = _roles(facts.orders, facts.positions, ledger)
    names = {order["instrument"] for order, _ in items}
    exits = _liquidation_exits(facts, names)
    if saved:
        _liquidation_exits_reviewed[batch] = exits
    return dict(
        batch=batch if saved else None, confirm_text=typed, expires_at=saved[0]["consent_expires_at"] if saved else None,
        positions=[dict(intent=intent["id"], instrument=order["instrument"], quantity=order["quantity"], value=_money(value))
                   for intent, (order, value) in zip(saved, items)],
        skipped=skipped, cancels=[_shown_order(order, roles, ledger) for order in facts.orders if _is_open(order)
                                 and (order.ref in exits or roles[id(order)] == "entry" and not _liquidation_protection(order))], locks=closed,
        warnings=["Open entry orders are cancelled first. Closing orders are cancelled only for a position being sold.",
                  "Market orders can fill below the values shown."])


_OPENING_SIDES = frozenset({"BUY", "BUY_TO_OPEN", "SELL_TO_OPEN", "SELL_SHORT", "SELL_SHORT_EXEMPT"})


def _liquidation_protection(order):
    legs = _legs(order)
    if any(leg.side in _OPENING_SIDES for leg in legs):
        return False
    return bool(_sells(order)) and (order.group or order.legs or "STOP" in (order.order_type or "").upper())


def _grouped_liquidation_exit(facts, name):
    return any(_is_open(order) and (order.group or order.legs) and not any(leg.side in _OPENING_SIDES for leg in _legs(order))
               and any(leg.symbol in (None, name) for leg in _sells(order))
               for order in facts.orders or ())


def _liquidation_exits(facts, names):
    return frozenset(order.ref for order in facts.orders or () if order.ref and order.symbol in names and _is_open(order)
                     and not order.group and not order.legs and order.side in ("SELL", "SELL_TO_CLOSE"))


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
            _require_accepting_claims()
            _require_locks(path, db, row, "exit")
            if items[0]["session"] != session:
                raise HTTPException(409, "This liquidation was prepared in another session. Prepare it again.")
            if words(typed) != items[0]["typed_text"]:
                raise HTTPException(422, f"Type {items[0]['typed_text']} to confirm.")
            if lapsed := _now() >= datetime.fromisoformat(items[0]["consent_expires_at"]):
                _void(db, "batch=?", (batch,), "The confirmation expired.")
            else:
                for run in db.execute("SELECT id FROM live_automation_runs WHERE account=? AND state<>'stopped'", (account,)):
                    disarm(db, run["id"], "The owner confirmed a liquidation.")
                db.execute("UPDATE live_order_intents SET confirmed_at=? WHERE batch=?", (stamp(_now()), batch))
        if lapsed:
            raise HTTPException(409, "The confirmation expired. Prepare the liquidation again.")
        return row, items, True
    row, items, admitted = await asyncio.to_thread(admit)
    reviewed_exits = _liquidation_exits_reviewed.pop(batch, frozenset()) if admitted else frozenset()
    results, problems = [], []
    if admitted:
        try:
            results, _ = await _cancel_orders(path, row, role="entry", preserve_stops=True)
            if any(not result["ended"] for result in results):
                problems.append("Some entry orders could not be confirmed cancelled. Check them at Schwab.")
        except Exception as error:
            problems.append(_liquidation_problem(error))
        for item in items:
            try:
                await _liquidate_one(path, profile, session, row, item, results, reviewed_exits)
            except Exception as error:
                reason = _liquidation_problem(error)
                problems.append(f"{item['instrument']}: {reason}")

                def void():
                    with transaction(path) as db:
                        _void(db, "id=?", (item["id"],), reason)
                try:
                    await asyncio.to_thread(void)
                except Exception as save_error:
                    log.error("The LIVE liquidation failure could not be saved (%s).", type(save_error).__name__)
    view = await _orders_view(path, row, await _read(path, row))

    def on_sale():          # what the owner sells now needs no warning any more
        with transaction(path) as db:
            db.execute("""UPDATE live_automation_lots AS lot SET left_behind=NULL WHERE lot.account=? AND lot.left_behind IS NOT NULL
                          AND EXISTS (SELECT 1 FROM live_order_intents WHERE batch=? AND state='filled' AND instrument=lot.symbol
                          AND CAST(filled_quantity AS REAL)>=quantity AND quantity>=lot.remaining)""",
                       (account, batch))
    if admitted:
        await asyncio.to_thread(on_sale)
    statuses = [await asyncio.to_thread(_status_of, path, profile, item["id"]) for item in items]
    if admitted:
        for item in statuses:
            if item["state"] == "rejected":
                problems.append(f"The market sale for {item['instrument']} was refused. Check the position and orders at Schwab.")
            elif item["state"] == "unknown":
                problems.append(f"Schwab's answer to the market sale for {item['instrument']} is unknown. Check there before retrying.")
    return dict(batch=batch, cancelled=results, problem=" ".join(problems) or None, orders=statuses,
                **{name: view[name] for name in SEEN})


def _liquidation_problem(error):
    if isinstance(error, HTTPException):
        reason = error.detail
        return (" ".join([reason["message"], *(lock["detail"] for lock in reason.get("locks", ()))])
                if isinstance(reason, dict) else str(reason))
    log.error("A LIVE liquidation step failed (%s).", type(error).__name__)
    return "A liquidation step failed. Check positions and orders at Schwab."


async def _liquidate_one(path, profile, session, account, item, results, reviewed_exits=frozenset()):
    facts = await _facts(account, item)
    await asyncio.to_thread(_sync, path, account, facts)
    name = item["instrument"]
    if _grouped_liquidation_exit(facts, name):
        raise HTTPException(409, "A grouped or multi-leg closing order can sell this holding. Review the group at Schwab.")
    refs = _liquidation_exits(facts, {name}) & reviewed_exits
    eligible = replace(facts, excluded_refs=refs)

    def check():
        with transaction(path) as db:
            row = _account(db, profile, account["id"])
            _require_accepting_claims()
            _require_locks(path, db, row, "exit")
            if _intent(db, profile, item["id"])["state"] != "prepared":
                return False
            review = _evaluate(db, row, item, eligible, _now(), own=item["id"])
            if review.failed:
                raise HTTPException(409, " ".join(review.failed))
            if (lot := lot_of(db, row["id"])) and lot["symbol"] == name:
                take_over(db, row["id"], "The owner liquidated the account.", stop_goes=bool(refs))
            return True

    if not await asyncio.to_thread(check):
        return
    if refs:
        cancelled, facts = await _cancel_orders(path, account, refs=refs, starting_facts=facts)
        results.extend(cancelled)
        facts = replace(facts, **await _quotes(item))
    await _admit(path, profile, session, account, item, batch=True, facts=facts)


# ------------------------------------------------------------------------------- switches, limits and activation

def status(path, profile):
    with _reading(path) as db:
        rows = db.execute("SELECT id FROM live_accounts WHERE profile=? AND kind='broker' AND status='active' ORDER BY created_at",
                          (profile,)).fetchall()
        switch, reason = _state(db, "global"), kill_reason(db)
        locks = [lock for lock in _locks(path, db) if lock["id"] != "kill"]
        recent = stamp(_now() - timedelta(days=1))
        alerts = [dict(account=item["account"], name=item["name"], text=item["reason"],
                       action="Check the original order and replacement at Schwab.")
                  for account in rows for item in db.execute(
                      """SELECT i.account, a.name, e.reason FROM live_order_intents i JOIN live_accounts a ON a.id=i.account
                         JOIN live_order_events e ON e.intent=i.id WHERE i.account=? AND i.profile=? AND i.created_at>=?
                         AND i.batch LIKE 'rep:%' AND e.reason LIKE ? ORDER BY e.id DESC LIMIT 10""",
                      (account["id"], profile, recent, REPLACE_ALERT + "%"))]
        return dict(
            locked=not all(lock["open"] for lock in locks), locks=locks, consent_seconds=CONSENT_SECONDS,
            kill=dict(on=reason is not None, reason=reason, by_setting=_killed_by_setting(),
                      mode=kill_mode(db),
                      since=switch["killed_at"] if switch else None, note=switch["kill_reason"] if switch else None,
                      rearm_text=REARM),
            fees=dict(option_per_contract=str(OPTION_FEE_PER_CONTRACT), stock=str(STOCK_COMMISSION)),
            typed_above=dict(value=str(TYPED_NOTIONAL), equity_pct=str(TYPED_EQUITY_PCT)),
            suggested_limits=SUGGESTED_LIMITS, accounts=[_account_status(path, db, profile, row["id"]) for row in rows],
            order_alerts=alerts)


def _account_status(path, db, profile, account):
    try:
        row = _account(db, profile, account)
    except HTTPException as error:
        row = db.execute("SELECT * FROM live_accounts WHERE id=?", (account,)).fetchone()
        return dict(account=account, provider=row["provider"], name=row["name"], mask=row["mask"], orders_available=False,
                    can_cancel=False, reason=error.detail)
    state, problem = _state(db, account), _activation_problem(db, row)
    return dict(account=account, provider=row["provider"], name=row["name"], mask=row["mask"],
                orders_available=row["execution"] == "locked", reason=untradable(row),
                can_cancel=not _read_only(db, row) and all(lock["open"] for lock in _locks(path, db, role="cancel")),
                active=problem is None, problem=problem, activated_at=state and state["activated_at"],
                rearm_needed=bool(state is None or state["rearm_needed"]), rearm_text=REARM,
                activation_text=phrase("ACTIVATE LIVE TRADING", row),
                limits=limits_of(db, account),
                unresolved=sum(item["state"] == "unknown" for item in _open_rows(db, account)))


def set_limits(path, profile, account, limits, hand_over=None):
    """Save the limits and require a fresh activation for entries."""
    values = {name: _text(value) if isinstance(value, Decimal) else int(value) for name, value in limits.items()}
    with transaction(path) as db:
        _account(db, profile, account)
        before, handed = limits_of(db, account), {}
        db.execute(f"""INSERT INTO live_risk_limits (account, {', '.join(LIMITS)}, updated_at) VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(account) DO UPDATE SET {', '.join(f'{name}=excluded.{name}' for name in (*LIMITS, 'updated_at'))}""",
                   (account, *(values[name] for name in LIMITS), stamp(_now())))
        if before != limits_of(db, account):
            handed = _require_no_lot(db, [account], hand_over, "The limits changed.")
            db.execute("UPDATE live_execution_state SET rearm_needed=1, epoch=epoch+1, updated_at=? WHERE scope=?",
                       (stamp(_now()), account))
            _void(db, "account=? AND role='entry'", (account,), "The limits changed.")
        return {**_account_status(path, db, profile, account), **handed}


def _switch_off(db, account, reason):
    db.execute("UPDATE live_execution_state SET activated_at=NULL, rearm_needed=1, epoch=epoch+1, updated_at=? WHERE scope=?",
               (stamp(_now()), account))
    _void(db, "account=?", (account,), reason)


async def activate(path, profile, account, typed):
    """Save the owner's activation, after typed words, limits and a clean fresh read. It opens lock 3 only: buying also needs
    this account's own re-arm."""
    row = await asyncio.to_thread(_load, path, profile, account)
    if words(typed) != phrase("ACTIVATE LIVE TRADING", row):
        raise HTTPException(422, f"Type {phrase('ACTIVATE LIVE TRADING', row)} to activate this account.")
    facts = await _read(path, row)
    if None in (facts.balances, facts.positions, facts.orders) or not facts.orders_complete:
        raise HTTPException(503, f"Schwab's balances, positions and orders must be readable first. {facts.message}".strip())

    def save():
        with transaction(path) as db:
            now, current, limits = stamp(_now()), _account(db, profile, account), limits_of(db, account)
            if problem := untradable(current):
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
                          epoch=live_execution_state.epoch+1, updated_at=excluded.updated_at""",
                       (account, account, now, current["generation"], sha256(words(typed).encode()).hexdigest(),
                        json.dumps(limits), 1, now))
            return _account_status(path, db, profile, account)
    return await asyncio.to_thread(save)


def deactivate(path, profile, account, hand_over=None):
    with transaction(path) as db:
        _account(db, profile, account)
        handed = _require_no_lot(db, [account], hand_over, "The account was switched off.")
        _switch_off(db, account, "The account was switched off.")
        return {**_account_status(path, db, profile, account), **handed}


def _engage(db, reason, mode="halt_all"):
    if mode == "kill_new_risk" and kill_mode(db) == "halt_all":
        raise HTTPException(409, "Halt All is already active. Release the kill switch first to switch modes.")
    now = stamp(_now())
    db.execute("""INSERT INTO live_execution_state (scope, killed, killed_at, kill_reason, updated_at, kill_mode)
                  VALUES ('global', 1, ?, ?, ?, ?)
                  ON CONFLICT(scope) DO UPDATE SET killed=1, killed_at=CASE killed WHEN 1 THEN killed_at ELSE excluded.killed_at END,
                  kill_reason=excluded.kill_reason, updated_at=excluded.updated_at, kill_mode=excluded.kill_mode""",
               (now, redact(reason or "")[:200], now, mode))
    db.execute("UPDATE live_execution_state SET rearm_needed=1, epoch=epoch+1, updated_at=? WHERE scope<>'global'", (now,))


async def kill(path, profile, reason, mode="halt_all"):
    """Stop entries before requesting cancellations. Protection stays available in both modes."""
    def engage():
        with transaction(path) as db:
            _engage(db, reason, mode)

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
    await asyncio.to_thread(_note_ledger, path)
    notes = ["New entries are blocked. Protective orders and automated exits remain available." if mode == "kill_new_risk" else
             "Automation buys nothing and sells nothing. Protective orders were left in place, and you can still sell.",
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
    if words(typed) != REARM:
        raise HTTPException(422, f"Type {REARM} to allow entries again.")
    if names := _killed_by_setting():
        raise HTTPException(409, f"{' and '.join(names)} is set. Remove it first.")
    with transaction(path) as db:
        owned = db.execute("SELECT 1 FROM live_accounts WHERE kind='broker' AND profile=? LIMIT 1", (profile,)).fetchone()
        activated = db.execute("""SELECT a.profile FROM live_execution_state s JOIN live_accounts a ON a.id=s.account
                                  WHERE s.activated_at IS NOT NULL""").fetchall()
        if not owned or (activated and not any(row["profile"] == profile for row in activated)):
            raise HTTPException(403, "Only the owner of a LIVE broker account can release the kill switch.")
        db.execute("UPDATE live_execution_state SET killed=0, killed_at=NULL, kill_reason=NULL, kill_mode='halt_all', "
                   "updated_at=? WHERE scope='global'",
                   (stamp(_now()),))
    _note_ledger(path)
    return status(path, profile)


def rearm_account(path, profile, account, typed):
    """The owner allows entries of one activated account again, after an activation, a restart or a kill."""
    with transaction(path) as db:
        row = _account(db, profile, account)
        if words(typed) != REARM:
            raise HTTPException(422, f"Type {REARM} to allow entries again.")
        if kill_reason(db) is not None:
            raise HTTPException(409, "The kill switch is on. Release it first.")
        if problem := _activation_problem(db, row):
            raise HTTPException(409, problem if "Activate" in problem else f"{problem} Activate it first.")
        db.execute("UPDATE live_execution_state SET rearm_needed=0, updated_at=? WHERE scope=?", (stamp(_now()), account))
        return _account_status(path, db, profile, account)


# ------------------------------------------------------------------------------- live automation: lots and the owner

def lot_of(db, account):
    """The account's lot that live automation has not finished, or None."""
    return db.execute(f"SELECT * FROM live_automation_lots WHERE account=? AND {UNFINISHED_LOT}", (account,)).fetchone()


def hand_over_text(*lots):
    return " ".join(["HAND OVER", *dict.fromkeys(lot["symbol"] for lot in lots)])


def note_run(db, run, change, cause, lot=None):
    """One line of the audit trail."""
    db.execute("INSERT INTO live_automation_events (run, lot, change, cause, at) VALUES (?,?,?,?,?)",
               (run, lot, change, redact(cause)[:300], stamp(_now())))


def disarm(db, run, cause):
    """Back to observing. It never touches a lot."""
    if db.execute("""UPDATE live_automation_runs SET mode='observe', armed_at=NULL, armed_until=NULL, armed_hash=NULL, updated_at=?
                     WHERE id=? AND mode='armed'""", (stamp(_now()), run)).rowcount:
        note_run(db, run, "armed -> not armed", cause)


def lot_orders(db, lot):
    """The orders of a lot with what Schwab said about them, oldest first."""
    return db.execute("""SELECT o.purpose, o.cancel_requested_at, i.*, (SELECT e.reason FROM live_order_events e WHERE e.intent=i.id
                             ORDER BY e.id DESC LIMIT 1) AS last FROM live_automation_orders o
                         JOIN live_order_intents i ON i.id=o.intent WHERE o.lot=? ORDER BY i.created_at, i.rowid""", (lot,)).fetchall()


def alive(orders, purpose):
    return next((row for row in orders if row["purpose"] == purpose and row["state"] not in FINAL), None)


def left_to_fill(row):
    return row["quantity"] - math.ceil(Decimal(row["filled_quantity"] or 0))


def shares_of(lot, orders):
    """What the lot holds. Before it is opened that is what its buy has filled."""
    if lot["state"] == "opening" and orders and not lot["bought"]:
        return int(Decimal(orders[0]["filled_quantity"] or 0))
    return lot["remaining"]


def can_still_fill(lot, orders):
    """Shares that the buy may still bring: none once it is final."""
    buy = alive(orders, "entry")
    return min(left_to_fill(buy), buy["quantity"] - lot["bought"]) if buy else 0


def read_lately(lot):
    return lot["checked_at"] is not None and _now() - datetime.fromisoformat(lot["checked_at"]) <= UNREAD


def covered(lot, orders):
    """Whether confirmed working stops cover the shares, excluding orders being cancelled."""
    held = shares_of(lot, orders)
    return held > 0 and sum(left_to_fill(row) for row in orders if row["purpose"] == "protect"
                           and row["state"] in ("working", "partial") and row["cancel_requested_at"] is None) >= held


def _shares(number):
    return f"{number} share{'s' * (number != 1)}"


def _stop_note(lot, stops, held, stop_goes):
    if not stops:
        return f"Nothing protects the {_shares(held)} at Schwab. Place a stop there, or sell them."
    if stop_goes or any(stop["cancel_requested_at"] for stop in stops):
        return f"The stop at Schwab is being cancelled, so nothing may protect the {_shares(held)}. Place a stop there, or sell them."
    confirmed = [stop for stop in stops if stop["state"] in ("working", "partial")]
    if not confirmed:
        return f"It is not certain that a stop for the {_shares(held)} rests at Schwab. Look there, and place one if not."
    part = min(sum(left_to_fill(stop) for stop in confirmed), held)
    coverage = (f"a stop for {_shares(part)} rested there at ${confirmed[0]['stop_price']}" if len(confirmed) == 1 else
                f"stops for {_shares(part)} rested there")
    if not read_lately(lot):
        when = f"When Schwab was last read, at {et(datetime.fromisoformat(lot['checked_at']), _now())}," if lot["checked_at"] else "At last"
        tail = "Look whether it is still there." if len(confirmed) == 1 else "Look whether the stops are still there."
        return f"{when} {coverage}. {tail}"
    rest = f" Nothing protects the other {held - part}: place a stop for them there, or sell them." if part < held else ""
    if len(confirmed) == 1:
        return f"A stop for {_shares(part)} rests at Schwab at ${confirmed[0]['stop_price']}.{rest}"
    return f"Stops for {_shares(part)} rest at Schwab.{rest}"


def _still_held(path, account, facts):
    """What is left of the positions that automation made and the owner has by now: what their buy brought after that is added,
    and none is larger than what the account holds. At 0 it is over, and the same ticker bought again later is not automation's."""
    with _reading(path) as db:
        rows = db.execute("""SELECT l.*, i.state AS buy, i.filled_quantity AS filled, i.updated_at AS buy_at FROM live_automation_lots l
                             JOIN live_automation_orders o ON o.lot=l.id AND o.purpose='entry' JOIN live_order_intents i ON i.id=o.intent
                             WHERE l.account=? AND l.state='handed_over' AND (l.remaining>0 OR CAST(i.filled_quantity AS REAL)>l.bought)""",
                          (account["id"],)).fetchall()
    changed = []
    for row in rows:
        bought = max(row["bought"], min(row["ordered"], int(Decimal(row["filled"] or 0))))
        left, shares = row["remaining"] + bought - row["bought"], holding(facts, row["symbol"])[0]
        since = max(datetime.fromisoformat(row["closed_at"]), datetime.fromisoformat(row["buy_at"]))
        if shares is not None and row["buy"] in FINAL and facts.begun - since > POSITIONS_LAG:
            left = min(left, int(shares))
        if (bought, left) != (row["bought"], row["remaining"]):
            changed.append((bought, left, row["id"], row["bought"], row["remaining"]))
    if changed:
        with transaction(path) as db:
            db.executemany("""UPDATE live_automation_lots SET bought=?, remaining=? WHERE id=? AND state='handed_over' AND bought=?
                              AND remaining=?""", changed)


def hand_over_note(db, lot, stop_goes=False, *, given=True):
    """All that holds once a position is the owner's: its stop, a sale on its way, and what its buy can still bring. With
    ``given`` False it stays with automation."""
    orders = lot_orders(db, lot["id"])
    held, more, sale = shares_of(lot, orders), can_still_fill(lot, orders), alive(orders, "exit")
    return " ".join(filter(None, (
        lot["state"] == "lost_track" and "Automation does not know any more how many shares you hold.",
        held and _stop_note(lot, [row for row in orders if row["purpose"] == "protect" and row["state"] not in FINAL],
                            held, stop_goes),
        sale and f"A sale of {_shares(left_to_fill(sale))} is on its way at Schwab.",
        more and f"{more}{' more' * bool(held)} share{'s' * (more != 1)} can still be bought, without a stop. " + (
            "Automation no longer cancels that buy: cancel it at Schwab." if given else "Schwab was asked to cancel that buy, or will be.")
    ))) or f"Automation holds no {lot['symbol']} and has no open order for it."


def take_over(db, account, cause, stop_goes=False):
    """The owner acts on the whole account: its run sends no more entries, and a lot is the owner's from now on, with
    whatever rests at Schwab. Without a stop for certain, for all it holds and can still get, a warning stays."""
    lot, now = lot_of(db, account), stamp(_now())
    if lot:
        orders, note = lot_orders(db, lot["id"]), hand_over_note(db, lot, stop_goes)
        held, more = shares_of(lot, orders), can_still_fill(lot, orders)
        safe = lot["state"] != "lost_track" and not more and (not held or covered(lot, orders) and read_lately(lot) and not stop_goes)
        db.execute("""UPDATE live_automation_lots SET state='handed_over', exit_reason='taken_over', note=?, left_behind=?, bought=max(bought, ?),
                      remaining=?, closed_at=?, updated_at=? WHERE id=?""",
                   (f"{cause} {note}", None if safe else f"{lot['symbol']} is yours now. {note}", held, held, now, now, lot["id"]))
        note_run(db, lot["run"], f"{lot['state']} -> handed_over", cause, lot["id"])
    for run in db.execute("SELECT id FROM live_automation_runs WHERE account=? AND state<>'stopped'", (account,)).fetchall():
        disarm(db, run["id"], cause)


def _require_no_lot(db, accounts, typed, cause):
    """Refuse while live automation manages a lot in one of these accounts, unless the owner takes them all over with one
    typed text that names every ticker. Returns what the answer has to say about it."""
    lots = [lot for account in accounts if (lot := lot_of(db, account))]
    if not lots:
        return {}
    wanted, names = hand_over_text(*lots), " and ".join(dict.fromkeys(lot["symbol"] for lot in lots))
    if words(typed) != wanted:
        raise HTTPException(409, dict(
            message=" ".join([f"Live automation still manages {names}. Take {'it' if len(lots) == 1 else 'them'} over first: automation "
                              "then sends nothing more there.",
                              *(f"{lot['symbol']}: " * (len(lots) > 1) + hand_over_note(db, lot) for lot in lots)]),
            confirm_text=wanted, hand_over=dict(lot=lots[0]["id"], instrument=names, quantity=sum(
                shares_of(lot, lot_orders(db, lot["id"])) for lot in lots))))
    for lot in lots:
        take_over(db, lot["account"], cause)
    return dict(handed_over=dict(symbol=names))


@contextmanager
def and_says(handed):
    """A refusal after a position changed hands says that too."""
    try:
        yield
    except HTTPException as error:
        if handed:
            error.detail = {**(error.detail if isinstance(error.detail, dict) else dict(message=error.detail)), **handed}
        raise


def release_lot(path, account, order, typed):
    """Before a ticket by hand in the ticker of a lot, a contract on it included. Other tickers are the owner's as always."""
    with _reading(path) as db:
        if (lot := lot_of(db, account)) is None or lot["symbol"] != _option(order)[0]:
            return {}
    with transaction(path) as db:
        return _require_no_lot(db, [account], typed, f"The owner trades {lot['symbol']} by hand.")


def release_accounts(db, accounts, typed, cause="The account became read-only."):
    """When accounts can no longer trade, in the transaction that says so: none has a lot, and no run of theirs stays armed."""
    handed = _require_no_lot(db, accounts, typed, cause)
    for account in accounts:
        take_over(db, account, cause)
    return handed


# ------------------------------------------------------------------------------- live automation: locks

def take_lease(path):
    """Make this process the one automation engine of the database, or renew it. False while another one is alive."""
    with transaction(path) as db:
        if _other_engine(db):
            return False
        db.execute("""INSERT INTO live_automation_lease (id, holder, heartbeat) VALUES (1, ?, ?)
                      ON CONFLICT(id) DO UPDATE SET holder=excluded.holder, heartbeat=excluded.heartbeat""", (HOLDER, stamp(_now())))
        return True


def _lease(db):
    """(holder, whether it is fresh)"""
    row = db.execute("SELECT * FROM live_automation_lease").fetchone()
    return (row["holder"], abs((_now() - datetime.fromisoformat(row["heartbeat"])).total_seconds()) < LEASE_SECONDS) if row else (
        None, False)


def engine_running(db):
    return _lease(db) == (HOLDER, True)


def _other_engine(db):
    holder, fresh = _lease(db)
    return fresh and holder != HOLDER


def arming_hash(db, account, run, evidence):
    """Everything an arming stands on. ``evidence`` is what qualifies for each ticker, as the engine reads it now."""
    state = _state(db, account["id"])
    parts = [run["id"], run["settings_hash"], limits_of(db, account["id"]), account["generation"],
             state and [state["activated_at"], state["epoch"]], evidence]
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def arming_problem(db, account, run, evidence):
    if run["mode"] != "armed":
        return "The run is not armed. Arm it for this session."
    if _now() >= datetime.fromisoformat(run["armed_until"]):
        return "The arming ended with its session."
    if run["armed_hash"] != arming_hash(db, account, run, evidence):
        return ("The settings, limits, connection, activation or evidence changed since the arming, or there was a kill or a "
                "restart. Arm the run again.")
    return None


def _run_problem(db, account, run):
    lot = lot_of(db, account["id"])
    if run["state"] != "running":
        return f"The run is {run['state']}."
    if lot and lot["state"] == "lost_track":
        return f"Automation lost track of {lot['symbol']}. Take the position over first."
    if any(db.execute("SELECT 1 FROM live_automation_orders WHERE intent=? AND run=?", (row["id"], run["id"])).fetchone()
           for row in _unfinished(db, "unknown", "account=?", (account["id"],))):
        return "An order of this run has an unknown outcome. Resolve it first."
    return None


def run_locks(path, db, account, run, evidence, *, entry=True, arming=True, selling=True):
    """The locks for an order of this run. Halt All blocks strategy exits. Protection stays available."""
    rows = [("automation_code", "Live automation in the code", LIVE_AUTOMATION_ACTIVATION_ALLOWED is True,
             "Live automation is locked in the code."),
            ("automation_setting", "BULLWARD_LIVE_AUTOMATION in .env", settings.file_setting("BULLWARD_LIVE_AUTOMATION") == "1",
             "BULLWARD_LIVE_AUTOMATION is not 1 in the .env file."),
            ("lease", "Automation engine", engine_running(db),
             "Live automation is not running in this copy of Bullward.")]
    if entry:
        problem = _run_problem(db, account, run)
        rows.append(("run", "The run", problem is None, problem))
        if arming:
            problem = arming_problem(db, account, run, evidence)
            rows.append(("arming", "Armed for this session", problem is None, problem))
    elif selling:
        problem = halted_sale_reason(db)
        rows.append(("kill", "Kill switch released", problem is None, problem))
    return _locks(path, db, account, "entry" if entry else "exit") + _lock_rows(rows)


# ------------------------------------------------------------------------------- live automation: reads and orders

class Busy(HTTPException):
    """Another order of the account is in the way. The same request can pass with new facts."""


def run_account(db, run):
    return _account(db, run["profile"], run["account"])


async def engine_read(path, account):
    """One read for the whole pass, taken into the ledger."""
    facts = await _facts(account, owner=False)
    missing = await asyncio.to_thread(_sync, path, account, facts, _missed[account["id"]] >= FOLLOW_READS - 1)
    _missed[account["id"]] = _missed[account["id"]] + 1 if missing else 0
    await _refresh_daily_loss(path, account, facts)
    return facts


async def evaluate_only(path, account, order, facts):
    """The checks of an order, without an intent, a preview or a request that writes."""
    facts = replace(facts, **await _quotes(order))

    def check():
        with _reading(path) as db:
            now = _now()
            return _evaluate(db, account, order, facts, now, loss=_daily_loss(path, account["id"], now))
    review = await asyncio.to_thread(check)
    return dict(ok=not review.failed, gates=review.gates, failed=review.failed)


def holding(facts, symbol):
    """(shares, average price) of a stock in a complete read. None: not read, short or not stated."""
    held = _held(facts.positions, symbol) if facts.positions is not None else None
    if held is None or held[1]:
        return None, None
    return held[0], next((row.average_price for row in facts.positions if row.symbol == symbol and not row.legs), None)


def complete(facts):
    return facts.positions is not None and facts.orders is not None and facts.orders_complete


def outside_orders(db, run, facts, symbol, since, lot=None):
    """Orders in this ticker that are open or may have filled since then, without those of this lot and those of the run that
    are over: an open order of an earlier lot is in the way like any other."""
    def newest(order):
        times = [order.entered_at, order.closed_at, *(fill.time for fill in order.fills)]
        return max((at for at in times if at), default=None)
    found = [order for order in _claims(facts) if any(leg.symbol == symbol for leg in _legs(order))
             and (_is_open(order) or ((order.filled is None or order.filled > 0) and (newest(order) or since) >= since))]
    own = {}
    for ref, row in _bound(db, found).items():
        own[ref] = db.execute("SELECT run, lot FROM live_automation_orders WHERE intent=?", (row["id"],)).fetchone()
    return [order for order in found if not (mine := own.get(order.ref)) or mine["lot"] != lot and (
        mine["run"] != run or _is_open(order))]


def protection_fill(db, lot, facts, now):
    """A broker-confirmed fill of the lot's own entry can cover an initial stop during position lag."""
    if not (lot["state"] in ("opening", "open") and lot["bought"] and complete(facts)):
        return 0
    orders = lot_orders(db, lot["id"])
    entry = orders[0]
    observed = next((order for order in facts.orders if order.ref and order.ref == entry["broker_ref"]), None)
    sent = datetime.fromisoformat(entry["dispatched_at"])
    if (not observed or not observed.filled or observed.outcome not in ("working", "known")
            or observed.symbol != lot["symbol"] or observed.side != "BUY"
            or outside_orders(db, lot["run"], facts, lot["symbol"], sent, lot["id"])):
        return 0
    latest = max((fill.time for fill in observed.fills if fill.time),
                 default=observed.closed_at or datetime.fromisoformat(entry["updated_at"]))
    return min(int(observed.filled), lot_left(db, lot)) if now - POSITIONS_LAG <= latest <= now + CLOCK_SLACK else 0


def automation_days(db, account, session, *, except_run=None):
    return db.execute("""SELECT d.* FROM live_automation_days d JOIN live_automation_runs r ON r.id=d.run
                         WHERE r.account=? AND d.session=? AND (? IS NULL OR r.id<>?) ORDER BY r.created_at, r.id""",
                      (account, session, except_run, except_run)).fetchall()


def not_flat(db, run, facts, symbol):
    """Why a run may not buy this ticker, or None: the whole holding has to be the lot."""
    if not complete(facts):
        return "Schwab's positions and orders could not be read completely."
    if problem := unsellable(facts, symbol):
        return f"Nothing is bought that could not be sold again. {problem}"
    shares, _ = holding(facts, symbol)
    if shares is None or shares:
        return f"The account already holds {symbol}. Automation trades only tickers it does not hold."
    if any(_is_open(order) and symbol in (leg.symbol, leg.underlying) for order in _claims(facts) for leg in _legs(order)):
        return f"The account has an open order in {symbol}."
    midnight = datetime.combine(_now().astimezone(EASTERN).date(), time(), EASTERN)
    if outside_orders(db, run, facts, symbol, midnight):
        return f"The account has a fill of today in {symbol} that the run did not make."
    return None


def never_settled(db):
    """The buys without a final answer from Schwab whose lot is closed. More shares can still arrive."""
    return db.execute(f"""SELECT o.run, l.symbol, i.quantity FROM live_order_intents i INDEXED BY live_intents_open
                          JOIN live_automation_orders o ON o.intent=i.id AND o.purpose='entry' JOIN live_automation_lots l ON l.id=o.lot
                          WHERE i.state='unknown' AND i.state NOT IN {_FINAL} AND l.state='closed'""").fetchall()


def unsettled_buys(db):
    """The lots whose buy is not final, whatever became of them: more shares can still arrive."""
    return [row["lot"] for row in db.execute(f"""SELECT o.lot FROM live_order_intents i INDEXED BY live_intents_open
                                                 JOIN live_automation_orders o ON o.intent=i.id AND o.purpose='entry'
                                                 WHERE i.state NOT IN {_FINAL}""")]


def lot_left(db, lot):
    """Shares of a lot that none of its sells has sold yet."""
    sold = db.execute("""SELECT coalesce(sum(CAST(i.filled_quantity AS REAL)), 0) FROM live_automation_orders o
                         JOIN live_order_intents i ON i.id=o.intent WHERE o.lot=? AND o.purpose<>'entry'""", (lot["id"],)).fetchone()[0]
    return lot["bought"] - math.ceil(sold)


def sale_problem(db, account, lot, facts):
    """Why the rest of a lot could not be sold at the market right now, on these facts, or None. Its stop counts as cancelled
    already: this is asked before one is taken away."""
    stops = [row for row in lot_orders(db, lot["id"]) if row["purpose"] == "protect" and row["state"] not in FINAL]
    order = ticket("sell", lot["symbol"], lot["remaining"], "market", None, None, "day", "normal", None)
    if any(row["state"] in ("unknown", "dispatching") for row in stops):
        return "A protective sell still needs confirmation."
    if stops and facts.orders is not None:
        refs = {row["broker_ref"] for row in stops if row["broker_ref"]}
        facts = replace(facts, orders=tuple(row for row in facts.orders if row.ref not in refs))
    return " ".join(_evaluate(db, account, order, facts, _now(),
                              cancelled_stops={row["id"] for row in stops}).failed) or None


def taken_away(orders):
    """The stop that automation cancelled and that nothing has replaced yet, or None. One that Schwab refused replaced nothing."""
    stop = next((row for row in reversed(orders) if row["purpose"] == "protect" and row["state"] not in ("void", "rejected")), None)
    return stop if stop and stop["state"] in FINAL and stop["cancel_requested_at"] and left_to_fill(stop) > 0 else None


def _puts_back(db, lot, order):
    """Whether this is the very stop that automation took away: at its price, and for no more than it still covered."""
    stop = taken_away(lot_orders(db, lot["id"]))
    return bool(stop) and order["stop_price"] is not None and Decimal(order["stop_price"]) == Decimal(stop["stop_price"]) and (
        order["quantity"] <= left_to_fill(stop))


def _entry_problem(db, account, run, job, order, facts, now, earlier):
    """What an entry needs in place of the owner's confirmation."""
    config = json.loads(run["settings"])
    if job is None or job["run"] != run["id"] or job["planned"] is None:
        return "This decision does not belong to the run."
    planned, limit = json.loads(job["planned"]), Decimal(order["limit_price"] or 0)
    if (order["role"], order["order_type"], order["time_in_force"], order["asset_type"]) != ("entry", "limit", "day", "equity"):
        return "Automation buys stocks with day limit orders only."
    if order["instrument"] != job["symbol"] or job["symbol"] not in {item["symbol"] for item in config["tickers"]}:
        return "This ticker does not belong to the run."
    if db.execute("SELECT 1 FROM live_automation_orders WHERE job=?", (job["id"],)).fetchone():
        return "This decision has its order already."
    if not timedelta(0) <= now - datetime.fromisoformat(job["ended_at"]) <= SIGNAL_AGE:
        return "The candle of this decision is too old."
    if db.execute(f"SELECT 1 FROM live_automation_lots WHERE run=? AND {UNFINISHED_LOT}", (run["id"],)).fetchone() or lot_of(
            db, account["id"]):
        return "The run still has a position."
    session = now.astimezone(EASTERN).date().isoformat()
    day = db.execute("SELECT * FROM live_automation_days WHERE run=? AND session=?", (run["id"], session)).fetchone()
    days = [*earlier, *([day] if day else [])]
    if stopped := next((record["stopped"] for record in days if record["stopped"]), None):
        return stopped
    if sum(record["entries"] for record in days) >= config["max_entries"]:
        return "The run has used its entries for today."
    if problem := not_flat(db, run["id"], facts, order["instrument"]):
        return problem
    waiting = [row for row in _unfinished(db, "prepared", "account=?", (account["id"],)) if now < _deadline(row)]
    if any(_option(row)[0] == order["instrument"] for row in _open_rows(db, account["id"]) + waiting):
        return f"Another order in {order['instrument']} is prepared or not finished."
    equity = facts.balances.equity if facts.balances else None
    if equity and sum(Decimal(record["realized"]) for record in days) <= -equity * Decimal(config["loss_pct"]) / 100:
        return "The loss limit of the run is reached for today."
    if equity is None or limit * order["quantity"] > equity * Decimal(config["position_pct"]) / 100:
        return "The order is above the run's limit per position."
    risk_taken = (limit - Decimal(planned["stop"])) * order["quantity"]
    if risk_taken > Decimal(job["planned_risk"]):
        return "The order risks more than was planned."
    if risk_taken > equity * Decimal(config["risk_pct"]) / 100 * RISK_SLACK:
        return "The order risks more than the run may per trade."
    return None


def _sell_problem(db, account, run, lot, order, purpose):
    """A sell is bounded by the run's own lot, never by what the account holds."""
    if lot is None or lot["run"] != run["id"] or lot["account"] != account["id"]:
        return "This position does not belong to the run."
    if lot["state"] not in ("open", "closing") and not (lot["state"] == "opening" and lot["remaining"]):
        return f"The position is {lot['state'].replace('_', ' ')}."
    if order["role"] != "exit" or order["asset_type"] != "equity" or order["instrument"] != lot["symbol"]:
        return "This order does not sell the position."
    remaining = min(lot["remaining"], lot_left(db, lot))
    if order["quantity"] > remaining:
        return "The order would sell more than the position."
    if purpose == "protect" and (order["order_type"], order["time_in_force"]) != ("stop", "gtc"):
        return "Protection is a stop order that stays until it is cancelled."
    working = [row for row in lot_orders(db, lot["id"]) if row["purpose"] != "entry" and row["state"] not in FINAL]
    if working and (purpose != "protect" or any(row["purpose"] != "protect" for row in working)):
        raise Busy(409, "Another sell order of this position has not ended yet.")
    if order["quantity"] + sum(left_to_fill(row) for row in working) > remaining:
        return "The combined sell orders would sell more than the position."
    return None


def _claim_for_run(path, run_id, purpose, lot_id, order, job_id, evidence, intent, facts, allow_position_lag=False):
    """``_claim`` for a run: the order is written, checked and marked as on its way in one transaction, and an entry's lot
    begins in it. Nothing of it is left when a check fails."""
    now, entry = _now(), purpose == "entry"
    if entry:
        with _reading(path) as db:
            account_id = db.execute("SELECT account FROM live_automation_runs WHERE id=?", (run_id,)).fetchone()["account"]
            earlier = automation_days(db, account_id, now.astimezone(EASTERN).date().isoformat(), except_run=run_id)
    with transaction(path) as db:
        _require_accepting_claims()
        run = db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run_id,)).fetchone()
        account = run_account(db, run)
        job = db.execute("SELECT * FROM live_automation_jobs WHERE id=?", (job_id,)).fetchone() if entry else None
        lot = None if entry else db.execute("SELECT * FROM live_automation_lots WHERE id=?", (lot_id,)).fetchone()
        proof = evidence(db, run, now) if entry else None
        locks = run_locks(path, db, account, run, proof, entry=entry, selling=purpose == "exit")
        put_back = purpose == "protect" and lot is not None and _puts_back(db, lot, order)
        if put_back and not next(lock["open"] for lock in locks if lock["id"] == "automation_setting"):
            # The owner switched automation off between the cancel of the stop and the sale: the stop goes back all the same.
            locks = [lock for lock in locks if lock["id"] not in ("automation_setting", "lease")]
        _require_open(locks)
        if problem := (_entry_problem(db, account, run, job, order, facts, now, earlier) if entry
                       else _sell_problem(db, account, run, lot, order, purpose)):
            raise HTTPException(409, problem)
        _settle_orphans(db, account["id"])
        if _unfinished(db, "dispatching", "account=?", (account["id"],)):
            raise Busy(409, "Another order of this account is being sent.")
        if _ended_unseen(db, account["id"], facts):
            raise Busy(409, "Another order of this account has just ended.")
        filled = protection_fill(db, lot, facts, now) if purpose == "protect" and allow_position_lag else 0
        loss = _daily_loss(path, account["id"], now) if entry else None
        review = _evaluate(db, account, order, facts, now, put_back=put_back, protection_fill=filled, loss=loss)
        if review.failed:
            raise HTTPException(409, dict(message="The order does not pass every check. " + " ".join(review.failed),
                                          gates=review.gates))
        row = _save_intent(db, run["profile"], f"run:{run_id}", account, order, review, None, now, intent=intent,
                           reason=f"Live automation: {purpose}.")
        _move(db, _intent(db, run["profile"], intent), "dispatching", "Sent by live automation.", dispatched_at=stamp(now))
        if entry:
            lot_id = _begin_lot(db, run, account, job, order, now)
        db.execute("INSERT INTO live_automation_orders (intent, run, lot, job, purpose) VALUES (?,?,?,?,?)",
                   (intent, run_id, lot_id, job_id if entry else None, purpose))
        note_run(db, run_id, f"{purpose} order", f"{_describe(row)} {row['order_type']} "
                                                f"{row['limit_price'] or row['stop_price'] or ''}".strip(), lot_id)
        return account, dict(_intent(db, run["profile"], intent), dispatch_epoch=_state(db, account["id"])["epoch"],
                             dispatch_purpose=purpose, dispatch_evidence=evidence, restore_stop=put_back,
                             signal_ended=job["ended_at"] if entry else None), True


def _begin_lot(db, run, account, job, order, now):
    planned, lot, moment = json.loads(job["planned"]), "ll_" + uuid4().hex, stamp(now)
    session = now.astimezone(EASTERN).date().isoformat()
    row = dict(id=lot, run=run["id"], account=account["id"], symbol=job["symbol"], interval=job["interval"], candle=job["candle"],
               strategy=job["strategy"], params=job["params"], evidence=job["evidence"], ordered=order["quantity"],
               stop_price=planned["stop"], exit_profile=json.dumps(planned["exit_profile"]),
               exit_state=json.dumps(planned["exit_state"]), session=session, created_at=moment, updated_at=moment)
    db.execute(f"INSERT INTO live_automation_lots ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    db.execute("UPDATE live_automation_jobs SET outcome='ordered', reason='The order was sent.' WHERE id=?", (job["id"],))
    db.execute("""INSERT INTO live_automation_days (run, session, entries) VALUES (?, ?, 1)
                  ON CONFLICT(run, session) DO UPDATE SET entries=entries+1""", (run["id"], session))
    return lot


async def submit_for_run(path, run_id, purpose, lot_id, order, job_id=None, *, evidence=None, allow_position_lag=False):
    """Send one order of a live run: ``entry`` for a decision (``job_id``), ``protect`` or ``exit`` for its lot. Returns the
    saved order. HTTPException: a lock or a check stopped it and nothing was sent. ``evidence`` reads what the arming covers,
    inside the claim. Only ``live_automation`` calls this."""
    if purpose not in ("entry", "protect", "exit"):
        raise ValueError("Unknown purpose.")

    def look():
        with _reading(path) as db:
            return run_account(db, db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run_id,)).fetchone())
    account, intent = await asyncio.to_thread(look), uuid4().hex
    for left in reversed(range(RUN_TRIES)):
        _require_accepting_claims()
        facts = await _facts(account, order, owner=False)
        await asyncio.to_thread(_sync, path, account, facts)
        if purpose == "entry":
            await _refresh_daily_loss(path, account, facts)
        try:
            await _to_the_end(path, intent, partial(_claim_for_run, path, run_id, purpose, lot_id, order, job_id, evidence, intent,
                                                    facts, allow_position_lag))
            break
        except Busy:
            if not left:
                raise
            await asyncio.sleep(FOLLOW_SECONDS)
    return await asyncio.to_thread(_status_of, path, account["profile"], intent)


def entry_cancel_addressable(row, facts):
    return bool(_order_id(row["id"]) or (facts is not None and row["broker_ref"] and any(
        order.ref == row["broker_ref"] and order.broker_order_id and _is_open(order) for order in facts.orders or ())))


async def cancel_for_run(path, run_id, intent, *, selling=True, entry_facts=None):
    """Ask Schwab once to cancel an order of this run. What came of it is for the next reads to say. A stop is taken away only
    while the order that has to follow could be sent: every lock of it is open, and it would pass on what Schwab says now. That
    is a sale, or with ``selling`` False a stop for more shares."""
    def look():
        with _reading(path) as db:
            row = db.execute("""SELECT i.*, o.purpose, o.lot FROM live_automation_orders o JOIN live_order_intents i ON i.id=o.intent
                                WHERE o.intent=? AND o.run=?""", (intent, run_id)).fetchone()
            if row is None:
                raise HTTPException(404, "This order does not belong to the run.")
            return _account(db, row["profile"], row["account"]), row
    account, row = await asyncio.to_thread(look)
    order_id, protects = _order_id(intent), row["purpose"] == "protect"
    if order_id is None and not row["broker_ref"]:
        return False
    await asyncio.to_thread(_cancel_allowed, path, account)
    facts = await engine_read(path, account) if protects or (order_id is None and entry_facts is None) else entry_facts
    if order_id is None:
        order_id = next((order.broker_order_id for order in facts.orders or ()
                         if row["broker_ref"] and order.ref == row["broker_ref"] and _is_open(order)), None)
    if order_id is None:
        return False

    def ask():          # before the request: a cancelled order must never look like the owner's doing, or the other way round
        with transaction(path) as db:
            if _intent(db, row["profile"], intent)["state"] in FINAL:
                return False
            if protects:
                run = db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run_id,)).fetchone()
                lot, now = db.execute("SELECT * FROM live_automation_lots WHERE id=?", (row["lot"],)).fetchone(), run_account(db, run)
                _require_open(run_locks(path, db, now, run, None, entry=False, selling=selling), "The stop was not cancelled.")
                if problem := sale_problem(db, now, lot, facts):
                    raise HTTPException(409, f"The stop was not cancelled. {problem}")
            db.execute("UPDATE live_automation_orders SET cancel_requested_at=? WHERE intent=?", (stamp(_now()), intent))
            return True
    if not await asyncio.to_thread(ask):
        return False
    receipt = await _transport(account).cancel(account["fingerprint"], order_id)
    await asyncio.to_thread(_note_cancel, path, intent, receipt)
    return True
