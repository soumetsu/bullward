"""Paper venues. Only the fixed Webull sandbox can receive an external order."""
import asyncio
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, UTC
from decimal import Decimal as D
from hashlib import sha256
from itertools import count
import json
import logging
from pathlib import Path
import sqlite3
from threading import RLock
from typing import NamedTuple
from uuid import uuid4

from . import option_chain as options, order_hours, risk, webull
from .brokers import redaction
from .paper import transaction, MAX_DECISION_AGE, option_sale, option_sale_gain
from .timeframes import EASTERN, INTERVAL_MINUTES, trading_bounds

lock = RLock()  # Compatibility name; used only for short local account-link mutations.
_order_locks_guard = RLock()
_order_locks = {}
_dispatch_locks = {}
_buy_locks = {}
_buy_turns = {}  # (database, book) -> how many purchases have held the buy lock
_account_keys = {}  # link fingerprint -> account key; memory only, never stored or logged
_sync_numbers = count(1)
_placing = set()  # tickets whose PLACE request is still queued or in flight in this process
_replacing = set()  # orders whose REPLACE request is still queued or in flight in this process
_synced = {}  # (database, book) -> number of the newest saved refresh
_detail_turns = {}  # (database, book) -> how many refreshes have asked for order details
HISTORY_PAGES = 5
OPEN_PAGES = 20
TRACK_SECONDS = 5.0  # working automated orders are checked this often, between the full 30 s polls
TRACK_LIMIT = 2      # per pass; the sandbox allows about 30 order reads a minute
UNCERTAIN_FAST = 120.0  # an order that ended without a certain quantity is read every pass until it is this old (seconds),
UNCERTAIN_PASSES = 3    # then on every third pass; never more than one such read per pass
DETAIL_READS = 5     # order details asked for in one full refresh; more unresolved orders take turns
ORDER_STATUS = {"partial_filled": "partially_filled"}
TERMINAL_ORDER_STATUSES = ("filled", "cancelled", "canceled", "rejected", "expired", "failed")
UNRESOLVED_STATUSES = ("preparing", "unconfirmed", "uncertain")     # tickets whose outcome only Webull's own report settles
NOT_TAKEN = (400, 401, 403, 417, 429)       # answers that prove Webull did not take a request
ORDER_TYPES = {"market": "MARKET", "limit": "LIMIT", "stop": "STOP_LOSS", "stop_limit": "STOP_LOSS_LIMIT"}
FROM_ORDER_TYPE = {theirs: ours for ours, theirs in ORDER_TYPES.items()}
PENDING = "pending_replacements"    # in the saved snapshot: ref -> the terms a replacement asked for and when it was sent
now = lambda: datetime.now(UTC).isoformat()


def order_key(code, option):
    return ("OPTION" if option else "EQUITY", code)


def symbol_order_lock(book, code, option):
    """Serialize one instrument without blocking unrelated symbols in the account."""
    key = (book, *order_key(code, option))
    with _order_locks_guard:
        return _order_locks.setdefault(key, RLock())


def entry_dispatch_lock(db, book):
    """Serialize the final automated BUY dispatch with Pause for its book."""
    with _order_locks_guard:
        return _dispatch_locks.setdefault((db.resolve(), book), RLock())


@contextmanager
def buy_lock(db, book):
    """One Webull purchase of a book at a time, whatever its symbol: they all spend the same cash. Held from the check of
    the cash until the purchase is on record. Always taken after the symbol lock and before the dispatch lock."""
    key = (Path(db).resolve(), book)
    with _order_locks_guard:
        lock = _buy_locks.setdefault(key, RLock())
    with lock:
        try:
            yield
        finally:
            _buy_turns[key] = buy_turn(db, book) + 1


def buy_turn(db, book):
    """Changes with every purchase. An account read before the turn changed may not show what that purchase spends."""
    return _buy_turns.get((Path(db).resolve(), book), 0)


class Outcome(NamedTuple):
    kind: str           # "working", "known", "refused" or "uncertain"
    filled: object      # units Webull stated as executed so far, or None
    price: object       # their average price, or None

    @property
    def settled(self):
        """The order is over and its executed quantity is certain. Nothing else may release or book units."""
        return self.kind in ("known", "refused")


def order_outcome(order, qty=None, seen=0):
    """The only place that decides what a Webull order report proves. ``qty`` is the ticket's size, for a report that
    leaves the order size out. ``seen`` is how many units earlier reports proved executed.

    working    the order is not over.
    known      it is over and Webull stated the executed quantity. FILLED states the whole order.
    refused    REJECTED or FAILED with no quantity and no execution price: it never executed.
    uncertain  it is over in any other way, or the report contradicts itself or an earlier one."""
    status = order.get("status")
    price = risk._dec(order.get("price"))
    price = order["price"] if price is not None and price > 0 else None
    total = risk._dec(order.get("qty"))
    total = total if total is not None and total > 0 else risk._dec(qty)
    filled = risk._dec(order.get("filled_qty"))
    if filled is not None and (filled < 0 or (total is not None and total % 1 == 0 and filled % 1)):
        filled = None
    if status not in TERMINAL_ORDER_STATUSES:
        return Outcome("working", filled, price)
    if filled is None and status == "filled":
        filled = total
    if filled is None:
        if status in ("rejected", "failed") and price is None and not seen:
            return Outcome("refused", D(0), None)
        return Outcome("uncertain", None, price)
    if filled < seen or (status == "filled" and total is not None and filled < total):
        return Outcome("uncertain", filled, price)
    return Outcome("known", filled, price)


def awaited_outcome(c, book, order, qty):
    """(whether a position still waits for this order's result, its outcome judged with everything on record): the ticket
    size and the units earlier reports proved executed. Use this for any order that has a ticket."""
    from .paper_automation import awaited_order
    waiting, seen = awaited_order(c, book, order)
    return waiting, order_outcome(order, qty, seen)


def remote_order_open(data, code, option):
    return list(order_key(code,option)) in data.get("open_order_keys",())


def unresolved_ticket(connection, book, code):
    placeholders=",".join("?" for _ in TERMINAL_ORDER_STATUSES)
    return bool(connection.execute(
        f"SELECT 1 FROM tickets WHERE book=? AND code=? AND status NOT IN ({placeholders})",
        (book,code,*TERMINAL_ORDER_STATUSES)).fetchone())


def unresolved_orders(c, book):
    """Webull orders of this book whose executed quantity is still unknown, as (id, side, qty, code): never answered or
    reported ("unconfirmed"), or ended without a certain quantity ("uncertain", see order_outcome). A position that
    still waits for its order counts whatever its ticket says. Indexed lookups only."""
    active = "p.book=? AND p.status IN ('pending','open','exiting','error','unresolved_exit')"
    week = (datetime.now(UTC) - timedelta(days=7)).isoformat()      # older ones only when they are the engine's own
    return c.execute(f"""
        SELECT id, side, qty, code FROM tickets WHERE book=? AND submitted>=? AND status IN ('unconfirmed','uncertain')
        UNION SELECT id, side, qty, code FROM tickets WHERE book=? AND side='BUY' AND job IS NOT NULL
            AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')
            AND status IN ('unconfirmed','uncertain')
        UNION SELECT t.id, t.side, t.qty, t.code FROM sandbox_book b, json_each(b.snapshot,'$.pending_replacements') s
            JOIN tickets t ON t.id=s.key AND t.book=b.book WHERE b.book=? AND t.status IN ('unconfirmed','uncertain')
        UNION SELECT t.id, t.side, t.qty, t.code FROM automation_positions p JOIN tickets t ON t.id=p.exit_ref
            WHERE {active} AND p.venue='webull' AND p.status='exiting' AND (t.status IN ('unconfirmed','uncertain')
                OR (t.status IN ('cancelled','canceled','expired') AND NOT coalesce(
                    json_extract(p.sizing,'$.exit_fill.ref')=t.id AND json_extract(p.sizing,'$.exit_fill.final'), 0)))
        UNION SELECT t.id, t.side, t.qty, t.code FROM automation_positions p JOIN tickets t ON t.id=p.entry_ref
            WHERE {active} AND p.venue='webull' AND p.status='pending'
                AND t.status IN ('unconfirmed','uncertain','cancelled','canceled','expired')
        UNION SELECT json_extract(s.value,'$.ref'), 'SELL', json_extract(s.value,'$.sold'), p.code
            FROM automation_positions p, json_each(p.sizing,'$.exit_uncertain') s WHERE {active}""",
                     (book, week, book, book, book, book, book)).fetchall()


def automation_flat(c, book):
    """Require zero holdings and resolution of automated orders before declaring the book flat."""
    if c.execute("""SELECT 1 FROM automation_positions WHERE book=?
                    AND status IN ('pending','open','exiting','error','unresolved_exit') LIMIT 1""", (book,)).fetchone():
        return False
    if c.execute("""SELECT 1 FROM paper_automation_jobs j JOIN paper_automation_runs r ON r.id=j.run_id
                    WHERE r.book=? AND j.status='routing' LIMIT 1""", (book,)).fetchone():
        return False
    link = linked(c, book)
    if link:
        data = json.loads(link["snapshot"])
        seen = data.get("positions_at")
        if not seen or "position_details" not in data or any(D(str(p["shares"])) != 0 for p in data["position_details"]):
            return False
        if c.execute("SELECT 1 FROM automation_positions WHERE book=? AND closed_at>? LIMIT 1", (book, seen)).fetchone():
            return False  # An exit or cancellation settled after that holdings snapshot.
        if c.execute("""SELECT 1 FROM tickets WHERE book=? AND side='BUY' AND job IS NOT NULL
                        AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed') LIMIT 1""", (book,)).fetchone():
            return False
        if any(order.get("filled_at") and order["filled_at"] > seen for order in data.get("broker_orders", ())):
            return False
        return not unresolved_orders(c, book)
    from .paper import holdings

    if any(row["shares"] for row in holdings(c, book)):
        return False
    if c.execute("SELECT 1 FROM contracts WHERE book=? AND qty>0 LIMIT 1", (book,)).fetchone():
        return False
    return not c.execute("""SELECT 1 FROM paper_orders o JOIN paper_automation_jobs j ON j.order_id=o.id
                            WHERE o.account_id=? AND o.side='buy' AND o.status='pending' LIMIT 1""", (book,)).fetchone()


def lost_order_refusal(c, book):
    """Why this book takes no new automated entries while the executed quantity of one of its Webull orders is unknown,
    or None: until that is known, neither the book's exposure nor its cash is."""
    if not linked(c, book):
        return None
    for row in unresolved_orders(c, book):
        if row["id"] not in _placing:       # still being sent
            return (f"The result of an earlier Webull order is unknown: {row['side']} of {row['qty']} {row['code']} (order "
                    f"{row['id'][:8]}) was never reported in full. New automated entries in this portfolio wait until it is.")
    return None


def _awaited_details(c, book):
    """Orders the full refresh asks Webull about one by one: every ticket that is not over, every unresolved order
    whatever its ticket says, and written-off or unpriced sales of recent positions."""
    from .paper_automation import LATE_REPORTS
    refs = [r[0] for r in c.execute("SELECT id FROM tickets WHERE book=? AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')",(book,))]
    if exists(c,"automation_positions"):
        refs += [r["id"] for r in unresolved_orders(c, book)]
        refs += [r[0] for r in c.execute("""
            SELECT json_extract(s.value,'$.ref') FROM automation_positions p, json_each(p.sizing,'$.exit_unpriced') s
                WHERE p.book=? AND p.status IN ('pending','open','exiting','error','unresolved_exit')
            UNION SELECT json_extract(s.value,'$.ref') FROM automation_positions p, json_each(p.sizing,'$.exit_unpriced') s
                WHERE p.book=? AND p.closed_at>=? AND p.status='closed'""",
                                         (book, book, (datetime.now(UTC) - LATE_REPORTS).isoformat()))]
    return list(dict.fromkeys(refs))


def option_baseline(c,book,cutoff):
    cash=D(0)
    held={}
    for r in c.execute("SELECT * FROM tickets WHERE book=? AND status='filled' AND submitted<?",(book,cutoff)):
        n=r["qty"]*(1 if r["side"]=="BUY" else -1)
        held[r["code"]]=held.get(r["code"],0)+n
        cash-=100*n*D(r["price"])
    for code,n in held.items():
        if n:
            if not exists(c,"option_marks"):
                return None
            row=c.execute("SELECT mark FROM option_marks WHERE code=? AND seen<? ORDER BY seen DESC LIMIT 1",(code,cutoff)).fetchone()
            if not row:
                return None
            cash+=100*n*D(row[0])
    return cash


def exists(c,name):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def linked(c,book):
    return exists(c,"sandbox_book") and c.execute("SELECT * FROM sandbox_book WHERE book=?",(book,)).fetchone()


def sandbox(path,params,body=None):
    return webull._market_request("/trading/"+path,params,body,paper=True)


def identity():
    accounts=[r for r in sandbox("accounts/list",{}) if r.get("account_class")=="INDIVIDUAL_CASH"]
    if len(accounts)!=1:
        raise ValueError("Expected exactly one Webull Individual Cash paper account.")
    key=accounts[0]["account_id"]
    fp=sha256(key.encode()).hexdigest()
    _account_keys[fp]=key
    redaction.register(key)
    return key,fp


def _account_key(db,book):
    """The linked account's key, read from Webull once per process; None when the link does not match."""
    with transaction(db) as c:
        link=linked(c,book)
    if not link:
        return None
    if link["fingerprint"] not in _account_keys:
        identity()
    return _account_keys.get(link["fingerprint"])


def _pages(path,params,limit,complete):
    """Every row of a paged list. A ``complete`` list raises when a page is missing; otherwise the pages read so
    far are returned (order history is newest first)."""
    rows,key,seen=[],None,set()
    for page in range(limit):
        try:
            reply=sandbox(path,dict(params,pagination_key=key) if key else params)
        except webull.WebullError:
            if complete or not page:
                raise
            return rows
        found,key=_page(reply,first=not page)
        if found is None:
            if complete:
                raise ValueError("Malformed Webull order list. Trading paused.")
            return rows
        rows+=found
        if not key:
            return rows
        if key in seen:
            break
        seen.add(key)
    if complete:
        raise ValueError("Incomplete Webull order list. Trading paused.")
    return rows


def _page(reply,first):
    """(order groups, next key) of one list page, or (None, None) when it is not a list this app can trust. A bare
    list has no cursor, so it is only valid as the whole answer."""
    key=None
    if isinstance(reply,dict):
        reply,key=reply.get("data"),reply.get("pagination_key")
    elif not first:
        return None,None
    if not isinstance(reply,list) or not (key is None or isinstance(key,(str,int))) or not all(
            isinstance(group,dict) and (group.get("client_combo_order_id") or group.get("client_order_id"))
            and isinstance(group.get("orders"),list) and group["orders"]
            and all(isinstance(order,dict) and order.get("symbol") and order.get("status") for order in group["orders"])
            for group in reply):
        return None,None
    return reply,key


def _position(p):
    """Documented fields first (cost_price, last_price, quantity); older total fields only as a fallback."""
    legs=p.get("legs") or [{}]
    units=D(str(p["quantity"]))*(D(str(legs[0].get("option_contract_multiplier") or 100))
                                 if p["instrument_type"]=="OPTION" else 1)
    def total(price,old):
        if p.get(price) not in (None,""):
            return str(D(str(p[price]))*units)
        return p[old]
    return dict(symbol=p["symbol"],shares=float(p["quantity"]),basis=total("cost_price","cost"),
                gain=p["unrealized_profit_loss"],price=p["last_price"],value=total("last_price","market_value"),
                instrument=p["instrument_type"],source="Webull paper")


def _orders(group,read_at):
    """Snapshot rows for one Webull order group; ``read_at`` is when the read that returned it began."""
    rows=[]
    for o in group["orders"]:
        status=o["status"].lower()
        rows.append(dict(ref=group.get("client_combo_order_id") or o.get("client_order_id") or group.get("client_order_id"),
            code=option_code(o) if o.get("instrument_type")=="OPTION" or o.get("option_symbol") else o["symbol"],
            side=o.get("side") or next(iter(o.get("legs") or [{}])).get("side","Order"),qty=o.get("total_quantity"),
            price=o.get("filled_price"),filled_qty=o.get("filled_quantity"),filled_at=o.get("filled_time_at"),
            submitted=o.get("place_time_at"),status=ORDER_STATUS.get(status,status),read_at=read_at))
        if hours:=order_hours.FROM_WEBULL.get(o.get("support_trading_session")):
            rows[-1]["hours"]=hours     # beyond regular hours
        if kind:=o.get("order_type"):
            rows[-1]["order_type"]=FROM_ORDER_TYPE.get(kind,str(kind).lower())
        rows[-1].update({name:o[name] for name in ("limit_price","stop_price","time_in_force") if o.get(name)})
    return rows


def option_code(entry):
    """OCC code for a Webull option position or order. Webull often leaves option_symbol empty and reports
    the underlying in symbol, with expiry, type and strike only on the single leg."""
    if entry.get("option_symbol"):
        return entry["option_symbol"]
    legs=entry.get("legs") or []
    if len(legs)!=1:
        raise ValueError("Only single-leg option positions are supported.")
    leg=legs[0]
    root=(leg.get("symbol") or entry.get("symbol") or "").upper()
    expiry=datetime.strptime(leg["option_expire_date"],"%Y-%m-%d").strftime("%y%m%d")
    side={"CALL":"C","PUT":"P"}[str(leg["option_type"]).upper()]
    strike=D(str(leg.get("option_exercise_price") or leg["strike_price"]))
    code=f"{root}{expiry}{side}{int(strike*1000):08d}"
    options.contract(code)
    return code


def download(key,pending=()):
    """The whole account. The first DETAIL_READS ``pending`` orders missing from the open list are also read one by one."""
    params=dict(account_id=key)
    balance=sandbox("assets/balances/get",dict(params,total_asset_currency="USD"))
    usd=next(a for a in balance["account_currency_assets"] if a["currency"]=="USD")
    positions_at=now()
    positions=sandbox("assets/positions/list",params)
    if len(positions)>=100:
        raise ValueError("Incomplete position list. Trading paused.")
    details=[]
    for p in positions:
        if p.get("currency")!="USD" or p["instrument_type"] not in ("OPTION","EQUITY") or D(p["quantity"])<0:
            raise ValueError("Only long USD equity and standard option positions are supported.")
        if p["instrument_type"]=="OPTION":
            p["symbol"]=option_code(p)
        details.append(_position(p))
    read_at=now()
    history=_pages("orders/historical-orders/list",params,HISTORY_PAGES,False)
    opened=_pages("orders/open-orders/list",params,OPEN_PAGES,True)
    groups={(g.get("client_combo_order_id") or g.get("client_order_id")):g for g in history}
    working={(g.get("client_combo_order_id") or g.get("client_order_id")):g for g in opened}
    groups.update(working)
    for ref in [ref for ref in pending if ref not in working][:DETAIL_READS]:
        try:
            detail=sandbox("orders/get",dict(account_id=key,client_order_id=ref))
            if detail.get("client_order_id")==ref and detail.get("orders"):
                groups[ref]=detail
        except webull.WebullError:
            pass  # Keep the durable fence if Webull cannot confirm the outcome.
    orders=[row for group in groups.values() for row in _orders(group,read_at)]
    open_order_keys = []
    for group in opened:
        for order in group.get("orders") or (group,):
            option_symbol = order.get("option_symbol")
            instrument = order.get("instrument_type") or ("OPTION" if option_symbol else "EQUITY")
            symbol = option_code(order) if instrument == "OPTION" else order.get("symbol")
            if symbol and instrument in ("EQUITY", "OPTION"):
                open_order_keys.append([instrument, symbol])
    return dict(cash=usd["cash_balance"],buying_power=usd["buying_power"],option_power=usd["option_buying_power"],
                value=usd["net_liquidation_value"],day_change=usd["day_profit_loss"],gain_loss=usd["unrealized_profit_loss"],
                position_details=details,broker_orders=orders,open_orders=len(opened),
                open_order_keys=open_order_keys,positions_at=positions_at,synced=now())


def _apply_order(c,book,order):
    """Reconcile one broker order report with its ticket, position and automation job."""
    from .paper_automation import _reserve_routed_position, reconcile_entry_fill, reconcile_exit_fill
    row=c.execute("SELECT job,status,qty FROM tickets WHERE book=? AND id=?",(book,order["ref"])).fetchone()
    if not row:
        return None
    outcome=order_outcome(order,row["qty"])
    waiting=False
    if outcome.kind!="working" and row["status"]!="filled":
        waiting,outcome=awaited_outcome(c,book,order,row["qty"])
    # Only a certain outcome ends a ticket. "uncertain" is not a finished status, so every fence that reads tickets holds.
    status="uncertain" if outcome.kind=="uncertain" else order["status"]
    # Reads can arrive out of order: a finished ticket never reopens, and a fill is final. "rejected" and "failed"
    # may be this app's own reading of a place reply, so a later broker report still corrects them.
    if row["status"]=="filled" or (row["status"]=="uncertain" and outcome.kind=="working") or (
            row["status"] in ("cancelled","canceled","expired") and not outcome.settled
            and not (waiting and outcome.kind=="uncertain")):
        status=row["status"]
    pending=resized_terms=_pending(c,book).get(order["ref"]) if row["status"] in UNRESOLVED_STATUSES else None
    resized=pending and "was_qty" in pending
    if pending:
        # FILLED without a quantity means the whole order, but which size: the old or the new one? Only Webull can say.
        if resized and order["status"]=="filled" and risk._dec(order.get("filled_qty")) is None and (
                risk._dec(order.get("qty"))!=D(pending["qty"])):
            outcome,status=Outcome("uncertain",None,outcome.price),"uncertain"
        if resized and outcome.kind=="working" and order["ref"] not in _replacing and _outgrew(order,pending):
            pending["outgrown"]=str(order["qty"])
            _set_pending(c,book,order["ref"],pending)
        if outcome.settled or (row["status"]=="unconfirmed" and outcome.kind=="working" and _shows(order,pending)):
            _set_pending(c,book,order["ref"],None)
            pending=None
        elif outcome.kind=="working":
            status=row["status"]        # an older report, or one from before the replacement took effect
    c.execute("UPDATE tickets SET status=? WHERE id=?",(status,order["ref"]))
    if not row["job"] and not pending and row["status"] not in TERMINAL_ORDER_STATUSES:
        # A size nobody asked for never becomes the ticket's.
        _apply_terms(c,book,dict(order,qty=None) if resized and _outgrew(order,resized_terms) else order)
    reconcile_exit_fill(c, order)
    if row["job"]:
        if order["side"] == "BUY" and (outcome.kind == "uncertain" or (outcome.filled or 0) >= 1):
            job = c.execute("SELECT run_id FROM paper_automation_jobs WHERE id=?", (row["job"],)).fetchone()
            if job:
                _reserve_routed_position(c, job["run_id"], row["job"], observed_fill=True)
        reconcile_entry_fill(c, order)
        c.execute("UPDATE paper_automation_jobs SET status=?,reason=? WHERE id=?",
                  (status,"Webull paper · "+order["code"]+" · "+str(order["price"] or status),row["job"]))
    return status


def _pending(c,book):
    """The replacements Webull has not shown yet, by order. Their tickets are unconfirmed or uncertain."""
    link=linked(c,book)
    return json.loads(link["snapshot"]).get(PENDING) or {} if link else {}


def _set_pending(c,book,ref,terms):
    data=json.loads(linked(c,book)["snapshot"])
    waiting=data.pop(PENDING,None) or {}
    waiting.pop(ref,None)
    if terms:
        waiting[ref]=terms
    if waiting:
        data[PENDING]=waiting
    c.execute("UPDATE sandbox_book SET snapshot=? WHERE book=?",(json.dumps(data),book))


def _read_since(order,wanted):
    return bool(order.get("read_at")) and datetime.fromisoformat(order["read_at"])>=datetime.fromisoformat(wanted["sent_at"])


def _shows(order,wanted):
    """Whether a working report proves a replacement: read after it was sent, and with every term it asked for."""
    return (_read_since(order,wanted) and order.get("order_type")==wanted["order_type"] and (order.get("time_in_force") or "DAY")==wanted["time_in_force"]
            and all(risk._dec(order.get(field))==D(wanted[field]) for field in ("qty","limit_price","stop_price") if field in wanted))


def _outgrew(order,wanted):
    """Whether a fill that met a change of size left the order larger than asked for. Webull does not document if the new
    size counts units that filled already. Nothing had filled when the change was sent, so a fill since then with a
    larger total can trade too much, whether Webull added the two or has not applied the change."""
    total,filled=risk._dec(order.get("qty")),risk._dec(order.get("filled_qty")) or 0
    return _read_since(order,wanted) and total is not None and total>D(wanted["qty"]) and (filled>0 or total>D(wanted["was_qty"]))


def _apply_terms(c,book,order):
    """Give a manual ticket the size and limit Webull reports. They differ only after a modification, which is recorded
    here and nowhere else: the ticket never claims a change that Webull has not shown."""
    ticket=c.execute("SELECT qty,price FROM tickets WHERE book=? AND id=?",(book,order["ref"])).fetchone()
    qty,limit=risk._dec(order.get("qty")),risk._dec(order.get("limit_price"))
    old=risk._dec(ticket["price"])
    if qty is None or qty<1 or qty%1:
        qty=ticket["qty"]
    price=_limit_text(limit) if limit is not None and limit>0 and limit!=old else ticket["price"]
    if (qty,price)!=(ticket["qty"],ticket["price"]):
        c.execute("UPDATE tickets SET qty=?,price=? WHERE book=? AND id=?",(int(qty),price,book,order["ref"]))


def save(c,book,data):
    previous = linked(c, book)
    waiting = {}
    if previous:
        old = json.loads(previous["snapshot"])
        _keep_sell_profit(data, old)
        waiting = {PENDING: old[PENDING]} if old.get(PENDING) else {}
    c.execute("UPDATE sandbox_book SET snapshot=? WHERE book=?",(json.dumps({**data,**waiting}),book))
    c.execute("UPDATE paper_accounts SET cash=? WHERE id=?",(data["cash"],book))
    for order in data["broker_orders"]:
        _apply_order(c,book,order)
    if exists(c,"automation_positions"):
        from .paper_automation import settle_late_reports
        settle_late_reports(c,book,data["broker_orders"])


def _keep_sell_profit(data, previous):
    """Use the last broker basis only when one sale accounts for the full position change."""
    old_orders = {order["ref"]: order for order in previous.get("broker_orders", [])}
    old_positions = {position["symbol"]: position for position in previous.get("position_details", [])}
    new_positions = {position["symbol"]: position for position in data.get("position_details", [])}
    changes = {}
    for order in data["broker_orders"]:
        old = old_orders.get(order["ref"], {})
        if order["status"] == "filled" and old.get("status") == "filled":
            if old.get("realized_pnl") is not None and old.get("price") == order["price"]:
                order["realized_pnl"] = old["realized_pnl"]
        was, new = order_outcome(old), order_outcome(order)
        old_exec, new_exec = was.filled or D(0), new.filled or D(0)
        ambiguous = "uncertain" in (was.kind, new.kind) and was != new
        if ambiguous or new_exec != old_exec or (
            order["status"] in ("filled", "partially_filled") and old.get("status") != order["status"]
        ):
            changes.setdefault(order["code"], []).append((order, old, old_exec, new_exec, ambiguous))
    for code, orders in changes.items():
        if len(orders) != 1 or code not in old_positions:
            continue
        order, old, old_exec, new_exec, ambiguous = orders[0]
        if ambiguous or order["side"] != "SELL" or order["status"] != "filled" or old_exec != 0:
            continue
        before = old_positions[code]
        try:
            held = D(str(before["shares"]))
            remaining = D(str(new_positions.get(code, {}).get("shares", 0)))
            quantity = D(str(order["qty"]))
            basis = D(str(before["basis"]))
            price = D(str(order["price"]))
            if all(value.is_finite() for value in (held, remaining, quantity, basis, price)) and (
                quantity > 0 and new_exec == quantity and held - remaining == quantity
                and remaining >= 0 and basis > 0 and price > 0
            ):
                multiplier = 100 if before.get("instrument") == "OPTION" else 1
                order["realized_pnl"] = str(quantity * (price * multiplier - basis / held))
        except ArithmeticError:
            continue


def link(db,profile):
    from .workspace import _add_portfolio,PortfolioSettings
    key,fp=identity()
    data=download(key)
    with lock:
        with transaction(db) as c:
            old=c.execute("SELECT book FROM sandbox_book WHERE fingerprint=?",(fp,)).fetchone()
            if old:
                book=old[0]
                if not c.execute("SELECT 1 FROM paper_portfolios WHERE id=? AND profile_id=?",(book,profile)).fetchone():
                    raise ValueError("This sandbox account is linked to another profile.")
            else:
                book=str(uuid4())
                _add_portfolio(c,profile,PortfolioSettings(name="Webull Paper · Individual Cash",symbol="◡"),book,data["value"])
                c.execute("INSERT INTO sandbox_book VALUES (?,?,?)",(book,fp,"{}"))
            save(c,book,data)
            return book


def refresh(db,book):
    """Read the whole account and save it, unless a refresh that started later already saved a newer one."""
    number=next(_sync_numbers)
    key,fp=identity()
    with transaction(db) as c:
        if not linked(c,book) or linked(c,book)["fingerprint"]!=fp:
            raise ValueError("Sandbox identity changed.")
        pending=_awaited_details(c,book)
    slot=(str(db),book)
    turn=_detail_turns[slot]=_detail_turns.get(slot,-1)+1
    first=turn*DETAIL_READS%len(pending) if len(pending)>DETAIL_READS else 0
    data=download(key,pending[first:]+pending[:first])
    with transaction(db) as c:
        if not linked(c,book) or linked(c,book)["fingerprint"]!=fp:
            raise ValueError("Sandbox identity changed. Relink before trading.")
        if _synced.get(slot,0)>number:
            return key,json.loads(linked(c,book)["snapshot"])
        save(c,book,data)
        _synced[slot]=number
    return key,data


def check_order(db,book,ref):
    """Read one order by its client ID and reconcile it. Returns its status, "missing" when Webull says the order
    does not exist (HTTP 417), or None when the outcome is unknown."""
    key=_account_key(db,book)
    if not key:
        return None
    read_at=now()
    try:
        detail=sandbox("orders/get",dict(account_id=key,client_order_id=ref))
    except webull.WebullError as error:
        return "missing" if error.http_status==417 else None
    return _record_detail(db,book,key,ref,detail,read_at)


def _record_detail(db,book,key,ref,detail,read_at):
    """Reconcile one answered orders/get. Its status, or None when it is not about this order and account."""
    if not isinstance(detail,dict) or detail.get("client_order_id")!=ref or not detail.get("orders"):
        return None
    status=None
    with transaction(db) as c:
        link=linked(c,book)
        if not link or link["fingerprint"]!=sha256(key.encode()).hexdigest():
            return None
        for order in _orders(detail,read_at):
            if order["ref"]==ref:
                status=_apply_order(c,book,order)
    return status


def _send_cancel(key,ref):
    sandbox("orders/cancel",{},json.dumps(dict(account_id=key,client_order_id=ref),separators=(",", ":")).encode())


def cancel_order(db,book,ref):
    """Ask Webull to cancel one order. The reply is never proof: the caller confirms with check_order."""
    try:
        key=_account_key(db,book)
        if not key:
            return False
        _send_cancel(key,ref)
    except webull.WebullError as error:
        logging.getLogger(__name__).warning("Webull did not confirm a cancel request (%s, HTTP %s)",error.status,error.http_status)
        return False
    return True


# ---------------------------------------------------------------- the owner's own cancel and modify

def _automation_owns(c,book,ref):
    """Whether automation sent this order. A protective sell has no job, only the position it closes."""
    return bool(c.execute("SELECT 1 FROM tickets WHERE book=? AND id=? AND job IS NOT NULL",(book,ref)).fetchone()
                or exists(c,"automation_positions") and c.execute(
                    """SELECT 1 FROM automation_positions WHERE book=? AND (entry_ref=? OR exit_ref=?
                       OR json_extract(sizing,'$.exit_dispatch_ref')=?) LIMIT 1""",(book,ref,ref,ref)).fetchone())


def _manual_target(db,book,ref,verb,allow_automated=False):
    """The instrument code of a working order the owner may cancel or modify; ValueError says why not. No network."""
    from .paper_automation import _reader
    with _reader(Path(db)) as c:
        link=linked(c,book)
        if not link:
            raise ValueError("This portfolio is not linked to a Webull paper account.")
        ticket=c.execute("SELECT code,qty,status FROM tickets WHERE book=? AND id=?",(book,ref)).fetchone()
        data=json.loads(link["snapshot"])
        rows=[order for order in data.get("broker_orders",()) if order["ref"]==ref]
        changing=ref in (data.get(PENDING) or {})
        automated=_automation_owns(c,book,ref)
    if not ticket and not rows:
        raise ValueError("Choose a Webull paper order in this portfolio.")
    if len(rows)>1:
        raise ValueError("This order is part of a bracket. Change it in Webull.")
    statuses=[ticket["status"]] if ticket else []
    statuses+=["uncertain" if order_outcome(order,ticket and ticket["qty"]).kind=="uncertain" else order["status"] for order in rows]
    if over:=next((status for status in statuses if status in TERMINAL_ORDER_STATUSES),None):
        raise ValueError(f"This order is already {over}.")
    if changing and verb=="modify":
        raise ValueError("Webull has not reported your last change of this order yet. Wait until it does, or cancel the order.")
    if changing and statuses[0]=="unconfirmed":
        statuses=statuses[1:]       # Webull showed this order working before the change, so it can be cancelled
    if ref in _placing or any(status in UNRESOLVED_STATUSES for status in statuses):
        raise ValueError("Webull has not confirmed the state of this order yet. Wait until it does, then try again.")
    if automated and not allow_automated:
        raise ValueError("Stop or pause automation before modifying an automated order." if verb=="modify" else
                         "Automation sent this order. Confirm that you want to cancel an automated order.")
    return ticket["code"] if ticket else rows[0]["code"]


def _manual_key(db,book):
    try:
        key=_account_key(db,book)
    except webull.WebullError as error:
        raise ValueError(_failure(error,"Nothing was sent.","")) from None
    if not key:
        raise ValueError("The linked Webull paper account could not be confirmed. Nothing was sent.")
    return key


def _failure(error,refused,unknown):
    """One failed Webull request in words, without identifiers: what is certain (``refused``) or not (``unknown``)."""
    if not error.sent:
        return "Webull could not be reached. "+refused
    if error.http_status==429:
        return "Webull's request limit was reached. "+refused+" Try again in a minute."
    if error.http_status==401:
        return "Webull rejected the paper account's sign-in. "+refused
    if error.http_status in NOT_TAKEN:
        words=_said(error)
        return "Webull refused the request. "+refused+(f' It says: "{words}"' if words else "")
    return ("Webull did not answer the request. "+(unknown or refused)).strip()


def _may_have_changed(error):
    """Whether the order itself is worth reading after this failure: Webull saw the request and judged the order, or
    never said what it did with it."""
    return error.sent and error.http_status not in (401,429)


def _reread(db,book,ref):
    """Best effort after a cancel or modify: read this order, then the account. Returns the status now on record. The
    monitor repeats both reads, so a failure here loses nothing."""
    from .paper_automation import _reader
    try:
        check_order(db,book,ref)
        refresh(db,book)
    except Exception as error:
        logging.getLogger(__name__).warning("Reading the Webull paper account after an order change failed (%s)",type(error).__name__)
    with _reader(Path(db)) as c:
        if ticket:=c.execute("SELECT status FROM tickets WHERE book=? AND id=?",(book,ref)).fetchone():
            return ticket["status"]
        orders=json.loads(linked(c,book)["snapshot"]).get("broker_orders",())
        return next((order["status"] for order in orders if order["ref"]==ref),None)


def cancel_manual_order(db,book,ref,*,allow_automated=False):
    """Ask Webull to cancel one working order for the owner. Its own report, never the reply, ends the order."""
    code=_manual_target(db,book,ref,"cancel",allow_automated)
    with webull.priority(webull.ORDER):
        failure=None
        with symbol_order_lock(book,code,len(code)>15):
            _manual_target(db,book,ref,"cancel",allow_automated)    # the order may have ended while this waited
            key=_manual_key(db,book)
            try:
                _send_cancel(key,ref)
            except webull.WebullError as error:
                failure=error
        if failure and not _may_have_changed(failure):
            raise ValueError(_failure(failure,"The order was not cancelled.",""))
        status=_reread(db,book,ref)
    ended={"filled":"The order is already filled.","cancelled":"Webull reports the order as cancelled."}.get(status)
    if failure and status!="cancelled":
        words=_failure(failure,"The order was not cancelled.","The cancel may still take effect, so check the order before you try again.")
        raise ValueError(f"{words} {ended}" if ended else words)
    return dict(ref=ref,status="cancel_requested",message=ended or
                "Webull took the cancel request. The order can still fill until Webull reports it as cancelled.")


def _tick_price(value,name):
    price=D(_positive_price(value,name))
    if price>1_000_000:
        raise ValueError(f"Invalid {name}.")
    tick=D(".01") if price>=1 else D(".0001")
    if price%tick:
        raise ValueError(f"The {name} must be a multiple of {tick}.")
    return price


def _replacement(order,ref,side,wanted):
    """(modify_orders item, new size, old size, most a purchase can cost, what the order it replaces already reserves) for
    one working stock order as Webull just reported it. Every value comes from that report or the owner; nothing is guessed.
    Webull's documentation does not say whether ``quantity`` counts units that already filled, so a partly filled order
    keeps its size, and a size that stays is not sent."""
    total,filled=risk._dec(order.get("total_quantity")),risk._dec(order.get("filled_quantity"))
    if total is None or total<=0 or total%1:
        raise ValueError("Webull did not state the size of this order. Nothing was sent.")
    qty=total if wanted["quantity"] is None else D(wanted["quantity"])
    if qty!=total and filled is None:
        raise ValueError("Webull did not state how much of this order has filled, so its quantity cannot be changed.")
    if qty!=total and filled!=0:
        raise ValueError("Part of this order has filled, so its quantity cannot be changed. Cancel the rest and place a new order.")

    hours=order_hours.FROM_WEBULL.get(order.get("support_trading_session"),order_hours.REGULAR)
    if wanted["hours"] not in (None,hours):
        raise ValueError("Webull cannot change the trading hours of a working order. Cancel it and place a new one.")

    was=FROM_ORDER_TYPE.get(order.get("order_type"))
    kind=wanted["order_type"] or was
    if was is None:
        raise ValueError("Webull reports an order type that cannot be modified here. Cancel it and place a new order.")
    if hours!=order_hours.REGULAR and kind!="limit":
        raise ValueError("Only a limit order works outside regular hours. Cancel this order and place a new one.")

    prices={}
    for field,name,kinds in (("limit_price","limit price",("limit","stop_limit")),("stop_price","stop price",("stop","stop_limit"))):
        if kind in kinds:
            value=wanted[field] if wanted[field] is not None else order.get(field) or None
            if value is None:
                raise ValueError(f"Enter a {name}.")
            prices[field]=_tick_price(value,name)
        elif wanted[field] is not None:
            raise ValueError(f"A {kind} order takes no {name}.")
    if kind=="stop_limit" and (prices["limit_price"]>prices["stop_price"] if side=="SELL" else prices["limit_price"]<prices["stop_price"]):
        raise ValueError("The limit price of a stop-limit sell cannot be above its stop price." if side=="SELL" else
                         "The limit price of a stop-limit buy cannot be below its stop price.")

    tif=wanted["time_in_force"] or order.get("time_in_force") or "DAY"
    if tif not in ("DAY","GTC"):
        raise ValueError("Time in force must be DAY or GTC.")
    if tif=="GTC" and kind=="market":
        raise ValueError("A market order works for one day only.")

    before={field:risk._dec(order.get(field)) for field in prices}
    if (qty,kind,prices,tif)==(total,was,before,order.get("time_in_force") or "DAY"):
        raise ValueError("The order already has these terms. Nothing was sent.")
    item=dict(client_order_id=ref,order_type=ORDER_TYPES[kind],time_in_force=tif,
              **{field:_limit_text(price) for field,price in prices.items()})
    if qty!=total:
        item["quantity"]=str(int(qty))
    if side=="BUY" and "limit_price" not in prices:
        raise ValueError("A market or stop buy has no highest price, so its cost cannot be checked. Use a limit or stop-limit order.")
    had=risk._dec(order.get("limit_price")) if was in ("limit","stop_limit") else None
    cost=(qty-(filled or 0))*prices["limit_price"] if side=="BUY" else D(0)
    reserved=(total-(filled or 0))*had if side=="BUY" and had is not None and had>0 else D(0)
    return item,qty,total,cost,reserved


def _fresh_account(db,book):
    """The whole account, read now. Nothing may be sized from an older or incomplete one."""
    try:
        return refresh(db,book)[1]
    except webull.WebullError as error:
        raise ValueError(_failure(error,"Nothing was sent.","The account could not be read first, so nothing was sent.")) from None
    except Exception as error:
        logging.getLogger(__name__).warning("Reading the Webull paper account before an order change failed (%s)",type(error).__name__)
        raise ValueError("The Webull paper account could not be read completely, so nothing was sent.") from None


def _committed_buys(db,book,ref):
    """What other purchases of this book may spend that Webull's buying power may not show yet: changed orders it has not
    reported, on any symbol, and orders sent today without an answer. Read it before the account, under the buy lock: a
    report that settles one of them can arrive after the balance was read."""
    from .paper_automation import _reader
    with _reader(Path(db)) as c:
        waiting=_pending(c,book)
        rows=c.execute("SELECT id,code,qty,price,status,submitted FROM tickets WHERE book=? AND id<>? AND side='BUY' "
                       "AND status IN ('unconfirmed','uncertain')",(book,ref)).fetchall()
    moment=datetime.now(UTC)
    return sum((D(waiting[row["id"]].get("extra","0")) if row["id"] in waiting else
                D(row["price"])*row["qty"]*(100 if len(row["code"])>15 else 1)
                if row["status"]=="unconfirmed" and not _session_over(row["submitted"],moment) else D(0) for row in rows),D(0))


@contextmanager
def _spend(db,book,ref,key,option,cost,turn):
    """Hold the buy lock while a checked purchase is sent. If another purchase came first since the account was read,
    read it again: both may have counted on the same cash."""
    with buy_lock(db,book):
        if buy_turn(db,book)!=turn:
            committed=_committed_buys(db,book,ref)
            fresh,data=refresh(db,book)
            if fresh!=key:
                raise ValueError("The linked paper account changed.")
            if min(D(data["cash"]),D(data["option_power" if option else "buying_power"]))-committed<cost:
                raise ValueError("Insufficient Webull paper buying power.")
        yield


def _check_cover(db,book,data,committed,ref,code,side,qty,total,cost,reserved):
    """A change that sells or spends more must be covered by the account just read, beside every other open order. Only
    the replaced order itself is left out."""
    from .paper_automation import _reader
    if side=="SELL" and qty<=total or side=="BUY" and cost<=reserved:
        return
    with _reader(Path(db)) as c:
        waiting=_pending(c,book)
        marks=",".join("?" for _ in TERMINAL_ORDER_STATUSES)
        others=c.execute(f"SELECT id,code,side,qty FROM tickets WHERE book=? AND id<>? AND status NOT IN ({marks})",
                         (book,ref,*TERMINAL_ORDER_STATUSES)).fetchall()
    if side=="SELL":
        held=sum(D(str(p["shares"])) for p in data["position_details"] if p["symbol"]==code)
        promised={}
        for order in data["broker_orders"]:
            if order["code"]!=code or order["side"]=="BUY" or order["ref"]==ref or (outcome:=order_outcome(order)).kind!="working":
                continue
            units=risk._dec(order["qty"])
            if units is None:
                raise ValueError("Webull did not state the size of another open sell order. Nothing was sent.")
            promised[order["ref"]]=promised.get(order["ref"],D(0))+max(units-(outcome.filled or 0),D(0))
        for row in others:      # not in Webull's list yet, over without a certain quantity, or being resized itself
            if row["code"]==code and row["side"]=="SELL":
                promised.setdefault(row["id"],D(row["qty"]))
                promised[row["id"]]=max(promised[row["id"]],D(waiting.get(row["id"],{}).get("qty",0)))
        if qty+(taken:=sum(promised.values()))>held:
            raise ValueError(f"Insufficient Webull holdings. The account holds {_limit_text(held)}"
                             +(f" and other open sell orders cover {_limit_text(taken)}." if taken else "."))
        return
    cash,power=risk._dec(data["cash"]),risk._dec(data["buying_power"])
    if cash is None or power is None or cost>cash-committed or cost-reserved>power-committed:
        raise ValueError("Insufficient Webull paper buying power."+(
            f" Other buy orders Webull has not confirmed yet may need {_limit_text(committed)}." if committed else ""))


def _fence_replacement(db,book,ref,code,side,order,item,qty,total,cost,reserved):
    """Put the replacement on record before it is sent, for an order placed elsewhere too. Returns the status to go back
    to if Webull refuses it, and the record. The ticket stays unconfirmed until a later report shows these terms or the
    end, and until then ``extra`` is what a purchase may spend beyond the order it replaces."""
    terms=dict(sent_at=now(),qty=str(int(qty)),**{field:item[field] for field in ("limit_price","stop_price","time_in_force") if field in item},
               order_type=FROM_ORDER_TYPE[item["order_type"]],extra=str(max(cost-reserved,D(0))),
               **({"was_qty":str(int(total))} if qty!=total else {}))
    status=order["status"].lower()
    status=ORDER_STATUS.get(status,status)
    price=risk._dec(order.get("limit_price")) or risk._dec(order.get("stop_price")) or D(0)
    marks=",".join("?" for _ in (*TERMINAL_ORDER_STATUSES,*UNRESOLVED_STATUSES))
    with transaction(db) as c:
        if not c.execute(f"""INSERT INTO tickets VALUES (?,?,?,?,?,?,'unconfirmed',?,NULL)
                             ON CONFLICT(id) DO UPDATE SET status='unconfirmed'
                             WHERE book=excluded.book AND job IS NULL AND status NOT IN ({marks})""",
                         (ref,book,code,side,int(risk._dec(order["total_quantity"])),_limit_text(price),now(),
                          *TERMINAL_ORDER_STATUSES,*UNRESOLVED_STATUSES)).rowcount:
            raise ValueError("The order changed while this was checked. Nothing was sent.")
        _set_pending(c,book,ref,terms)
    return status,terms


def _lift_fence(db,book,ref,status):
    """Webull certainly did not take the replacement, so the order is what it was."""
    with transaction(db) as c:
        _set_pending(c,book,ref,None)
        c.execute("UPDATE tickets SET status=? WHERE book=? AND id=? AND status='unconfirmed'",(status,book,ref))


def _outgrown(db,book,ref,terms):
    """The size Webull reports for a resized order that outgrew what was asked for, or None. The order may be over."""
    from .paper_automation import _reader
    with _reader(Path(db)) as c:
        data=json.loads(linked(c,book)["snapshot"])
    if size:=(data.get(PENDING) or {}).get(ref,{}).get("outgrown"):
        return size
    return next((str(order["qty"]) for order in data.get("broker_orders",()) if order["ref"]==ref and _outgrew(order,terms)),None)


def _stop_outgrown(db,book):
    """Cancel what is left of every order that outgrew a change of its size. Repeated with each poll until it ends."""
    from .paper_automation import _reader
    with _reader(Path(db)) as c:
        refs=[ref for ref,terms in _pending(c,book).items() if terms.get("outgrown")]
    with webull.priority(webull.ORDER):
        for ref in refs:
            cancel_order(db,book,ref)


def modify_manual_order(db,book,ref,*,quantity=None,order_type=None,limit_price=None,stop_price=None,time_in_force=None,hours=None):
    """Replace the terms of one working manual order at Webull. None keeps a term. Whatever the reply, the ticket stays
    unconfirmed until Webull's own report shows the new terms or the end of the order."""
    wanted=dict(quantity=quantity,order_type=FROM_ORDER_TYPE.get(order_type,order_type),limit_price=limit_price,
                stop_price=stop_price,time_in_force=time_in_force,hours=hours)
    if all(value is None for value in wanted.values()):
        raise ValueError("Choose what to change.")
    if quantity is not None and (type(quantity) is not int or not 1<=quantity<=1_000_000):
        raise ValueError("Enter a whole quantity from 1 to 1000000.")
    if wanted["order_type"] is not None and wanted["order_type"] not in ORDER_TYPES:
        raise ValueError("Choose a market, limit, stop or stop-limit order.")
    code=_manual_target(db,book,ref,"modify")
    if len(code)>15:        # its leg must name a size, and Webull does not say whether that counts contracts that filled
        raise ValueError("Webull option orders cannot be modified safely in place. Cancel and place a new order.")
    with webull.priority(webull.ORDER):
        failure=None
        with symbol_order_lock(book,code,False):
            key=_manual_key(db,book)
            with buy_lock(db,book):     # a sale waits too: the side is only known once Webull has reported the order
                _manual_target(db,book,ref,"modify")
                committed=_committed_buys(db,book,ref)
                account=_fresh_account(db,book)
                order=_working_report(db,book,key,ref,code)
                side=order.get("side")
                if side not in ("BUY","SELL"):
                    raise ValueError("Webull did not state the side of this order. Nothing was sent.")
                item,*sizing=_replacement(order,ref,side,wanted)
                _check_cover(db,book,account,committed,ref,code,side,*sizing)
                _manual_target(db,book,ref,"modify")        # the reports just read may have settled or changed it
                was,terms=_fence_replacement(db,book,ref,code,side,order,item,*sizing)
            body=json.dumps(dict(account_id=key,modify_orders=[item]),separators=(",", ":")).encode()
            _replacing.add(ref)
            try:
                reply=sandbox("orders/replace",{},body)
                if not isinstance(reply,dict) or not reply or reply.get("client_order_id",ref)!=ref:
                    failure=webull.WebullError("invalid")
            except webull.WebullError as error:
                failure=error
            finally:
                _replacing.discard(ref)
            refused=failure and (not failure.sent or failure.http_status in NOT_TAKEN)
            if refused:
                _lift_fence(db,book,ref,was)
        if failure and not _may_have_changed(failure):
            raise ValueError(_failure(failure,"The order was not changed.",""))
        status=_reread(db,book,ref)
        if not refused and "was_qty" in terms and (size:=_outgrown(db,book,ref,terms)):
            asked=status not in TERMINAL_ORDER_STATUSES and cancel_order(db,book,ref)
            if asked:
                status=_reread(db,book,ref)
            raise ValueError(f"Part of this order filled during the change, and Webull reports a size of {size} instead of {terms['qty']}. "
                             +(f"The order is {status}. Check what it filled." if status in TERMINAL_ORDER_STATUSES else
                               "Webull was asked to cancel the rest but has not confirmed it yet. Check the order." if asked else
                               "Webull did not confirm the cancel of the rest. It is tried again shortly. Check the order."))
    ended=f"The order is already {status}." if status in TERMINAL_ORDER_STATUSES else ""
    waits="" if ended or status not in UNRESOLVED_STATUSES else ("The order stays unconfirmed until Webull reports the new "
                                                                "terms. Do not place another one. You can still cancel it.")
    if refused or failure and (ended or waits):
        words=_failure(failure,"The order was not changed.","The change may still take effect." if waits else "")
        raise ValueError(" ".join(filter(None,(words,ended or waits))))
    return dict(ref=ref,status="replace_requested",
                message=ended or (f"Webull took the change. {waits}" if waits else "Webull reports the new terms."))


def _working_report(db,book,key,ref,code):
    """Webull's own current report of one order, reconciled first. Refuses one that is over, unclear or not a simple order."""
    read_at=now()
    try:
        detail=sandbox("orders/get",dict(account_id=key,client_order_id=ref))
    except webull.WebullError as error:
        raise ValueError(_failure(error,"Nothing was sent.","The order could not be read first, so nothing was sent.")) from None
    unclear=ValueError("Webull did not clearly report this order. Nothing was sent.")
    try:
        status=_record_detail(db,book,key,ref,detail,read_at)
        rows=_orders(detail,read_at) if isinstance(detail,dict) and detail.get("client_order_id")==ref else []
    except (KeyError,TypeError,AttributeError,ValueError):
        raise unclear from None
    if len(rows)!=1 or rows[0]["ref"]!=ref or rows[0]["code"]!=code:
        raise unclear
    if status is None:      # an order without a ticket: judge the report itself
        status=rows[0]["status"]
    if status in TERMINAL_ORDER_STATUSES:
        raise ValueError(f"This order is already {status}.")
    if order_outcome(rows[0]).kind!="working" or status in UNRESOLVED_STATUSES:
        raise ValueError("Webull has not confirmed the state of this order yet. Wait until it does, then try again.")
    order=detail["orders"][0]
    if order.get("combo_type",detail.get("combo_type")) not in (None,"","NORMAL"):
        raise ValueError("This order is part of a bracket. Change it in Webull.")
    return order


def entry_ttl(interval):
    """How long an unfilled automated entry may rest: one bar of its timeframe or 5 minutes, whichever is longer."""
    return timedelta(minutes=max(INTERVAL_MINUTES.get(interval, 0), 5))


def _entry_cancel_due(connection, book, ref, moment, partially_filled):
    """Check the same entry deadline the order had to meet at submission, even while its cancel is in flight."""
    from . import paper_automation as pa
    from . import standing

    entry = connection.execute(
        """SELECT r.enabled, r.paused_at, t.submitted, j.interval, j.symbol, j.run_id, j.snapshot_id,
                  p.instrument, p.run, p.created_at, p.exit_plan, p.entry_job FROM tickets t
           JOIN paper_automation_jobs j ON j.id=t.job JOIN paper_automation_runs r ON r.id=j.run_id
           LEFT JOIN automation_positions p ON p.entry_ref=t.id
           WHERE t.id=? AND t.book=? AND t.side='BUY'""", (ref, book)).fetchone()
    if not entry:
        return False
    if (entry["paused_at"] or not entry["enabled"] or partially_filled
            or moment - datetime.fromisoformat(entry["submitted"]) >= entry_ttl(entry["interval"])):
        return True
    cutoff = None
    if entry["instrument"] == "option":
        cutoff, _ = pa._option_timing(connection, entry, risk.ExitPlan.from_dict(json.loads(entry["exit_plan"])))
    elif entry["exit_plan"]:
        cutoff = risk.ExitPlan.from_dict(json.loads(entry["exit_plan"])).time_cutoff
    if cutoff:
        cutoff -= pa.ENTRY_CUTOFF_LEAD
    snapshot = pa._snapshot(connection, entry["snapshot_id"]) if entry["snapshot_id"] else None
    cfg = standing.position_settings(connection, entry) or pa._settings(connection, entry["run_id"])
    cfg = pa._entry_cfg(cfg, (snapshot or {}).get("facts"), connection=connection, run_id=entry["run_id"],
                        symbol=entry["symbol"], interval=entry["interval"])
    return bool((cutoff and moment >= cutoff) or standing.broker_cancel_due(connection, book, moment, cfg=cfg))


def cancel_paused_entries(db, book, key, data):
    """Cancel paused, stopped, expired or stale entries and any outstanding remainder of a partial BUY.
    Only automated BUY orders; protective SELLs belong to track_orders."""
    from .paper_automation import _reader

    moment = datetime.now(UTC)

    open_buys = {order["ref"]: (outcome.filled or 0) > 0 for order in data["broker_orders"]
                 if order["side"] == "BUY" and (outcome := order_outcome(order)).kind == "working" and order["ref"]}
    if not open_buys:
        return
    for ref, partially_filled in open_buys.items():
        with _reader(db) as connection:
            link = linked(connection, book)
            if not link or link["fingerprint"] != sha256(key.encode()).hexdigest():
                return
            if not _entry_cancel_due(connection, book, ref, moment, partially_filled):
                continue
        try:
            with webull.priority(webull.ORDER):
                _send_cancel(key, ref)
        except webull.WebullError:
            continue  # The next poll reconciles status and retries any order still open.


def decorate(c,p):
    book=p["id"]
    row=linked(c,book)
    if row:
        data=json.loads(row["snapshot"])
        changing=data.pop(PENDING,None) or {}
        p.update(data,webull=True,estimated=False,since_import=False,total_contributed="0")
        base=D(p["value"])-D(p["day_change"])
        p["day_change_percent"]=float(100*D(p["day_change"])/base) if base>0 else None
    elif exists(c,"contracts"):
        for r in c.execute("SELECT * FROM contracts WHERE book=?",(book,)):
            value=D(r["mark"])*100*r["qty"]
            p["position_details"].append(dict(symbol=r["code"],shares=r["qty"],instrument="OPTION",price=r["mark"],
                value=str(value),basis=r["basis"],gain=str(value-D(r["basis"])),observed_at=r["seen"],source="Last option mark"))
            p["estimated"]=True
    p["positions"]=[dict(symbol=x["symbol"],shares=x["shares"],instrument=x.get("instrument","EQUITY")) for x in p["position_details"]]
    p["tickets"]=[]
    if exists(c,"tickets"):
        ids={r[0] for r in c.execute("SELECT id FROM tickets WHERE book=? AND job IS NOT NULL",(book,))}
        if row and exists(c,"automation_positions"):    # a protective sell has no job
            ids|={ref for pair in c.execute("SELECT entry_ref,exit_ref FROM automation_positions WHERE book=?",(book,)) for ref in pair if ref}
        refs=json.dumps([order.get("ref") for order in p.get("broker_orders",[])])
        unresolved=dict(tuple(r) for r in c.execute("""SELECT id,status FROM tickets WHERE id IN (SELECT value FROM json_each(?))
                                              AND book=? AND status IN ('uncertain','unconfirmed')""",(refs,book)))
        for order in p.get("broker_orders",[]):
            if order.get("ref") in unresolved:      # Webull's own word would read as finished, or as if a change were known
                order["status"]=unresolved[order["ref"]]
                if (terms:=changing.get(order["ref"],{})).get("outgrown"):
                    order["warning"]=f"Larger than the {terms['qty']} you asked for. The rest is being cancelled."
            order["automated"]=order.get("ref") in ids
            order.pop("read_at",None)
        seen={o.get("ref") for o in p.get("broker_orders",[])}      # the cancel and modify routes name the order by it
        p["tickets"]=[dict({k:r[k] for k in ("code","side","qty","price","status","submitted")},automated=r["id"] in ids,**({"ref":r["id"]} if row else {}),
                           **({"realized_pnl":option_sale_gain(c,book,r["id"])} if not row and r["side"]=="SELL" else {})) for r in
                      c.execute("SELECT * FROM tickets WHERE book=? ORDER BY submitted DESC LIMIT 100",(book,)) if r["id"] not in seen]
    p["tickets"]+=p.pop("broker_orders",[])
    redaction.register(*(o.get("ref") for o in p["tickets"] if o.get("ref")),orders=True)       # a payload for a model never carries it
    p["tickets"].sort(key=lambda o:o.get("submitted") or "",reverse=True)
    p["exit_alerts"]=exit_alerts(c,book)


def exit_alerts(c,book):
    """Alerts the exit engine raised for active positions and those closed in the last day."""
    if not exists(c,"automation_positions"):
        return []
    rows=c.execute("""SELECT id,symbol,code,json_extract(sizing,'$.exit_alert') AS alert FROM automation_positions
                      WHERE book=? AND status IN ('pending','open','exiting','error','unresolved_exit')
                      UNION ALL SELECT id,symbol,code,json_extract(sizing,'$.exit_alert') FROM automation_positions
                      WHERE book=? AND closed_at>=? AND status='closed'""",
                   (book,book,(datetime.now(UTC)-timedelta(days=1)).isoformat())).fetchall()
    return [dict(id=r["id"],symbol=r["symbol"],contract=r["code"],**json.loads(r["alert"])) for r in rows if r["alert"]]


def poll(db):
    with transaction(db) as c:
        books=[r[0] for r in c.execute("SELECT book FROM sandbox_book")]
        codes=[r[0] for r in c.execute("SELECT DISTINCT code FROM contracts")]
    for book in books:
        try:
            key, data = refresh(db,book)
            _stop_outgrown(db, book)
            cancel_paused_entries(db, book, key, data)
        except Exception:
            continue  # Retain timestamped last success. Submission always requires a fresh read.
    if codes:
        for code,q in options.quotes(db,codes).items():
            if q.get("bid") is not None and q["time"]:
                with transaction(db) as c:
                    c.execute("UPDATE contracts SET mark=?,seen=? WHERE code=?",
                              (q["bid"],datetime.fromtimestamp(q["time"]/1000,UTC).isoformat(),code))


def track_orders(db, moment=None):
    """Between full polls, and even while they fail: read the working automated orders one by one, so a fill is
    protected within seconds, and cancel protective SELLs and stale automated BUYs that have rested past their limit.
    The exit engine then re-routes what is left of a SELL."""
    from . import paper_automation as pa

    moment = moment or datetime.now(UTC)
    with pa._reader(db) as c:
        if not exists(c, "sandbox_book") or not exists(c, "automation_positions"):
            return
        # A SELL stays here until its position settles, so a finished order with an unknown filled quantity is re-read.
        exiting = [dict(r) for r in c.execute(
            """SELECT p.*, t.id AS ticket, t.status AS ticket_status, t.submitted FROM automation_positions p
               JOIN sandbox_book b ON b.book=p.book JOIN tickets t ON t.id=p.exit_ref
               WHERE p.venue='webull' AND p.status='exiting' AND t.status NOT IN ('rejected','failed','preparing')
               ORDER BY t.submitted""")]
        entries = [dict(r) for r in c.execute(
            """SELECT t.book, t.id AS ticket, t.status AS ticket_status, t.submitted, 'pending' AS status,
                      EXISTS(SELECT 1 FROM automation_positions p WHERE p.entry_ref=t.id AND p.status<>'pending') AS partial
               FROM sandbox_book b CROSS JOIN tickets t ON t.book=b.book
               WHERE t.side='BUY' AND t.job IS NOT NULL AND t.status<>'preparing'
               AND t.status NOT IN ('filled','cancelled','canceled','rejected','expired','failed') ORDER BY t.submitted""")]
        for row in entries:
            row["due"] = _entry_cancel_due(c, row["book"], row["ticket"], moment, row["partial"])
    # An unanswered order of an earlier session needs no reads or cancel of its own: the full refresh keeps asking for
    # its report. An uncertain one is over, so it is only read again, less often.
    uncertain = [row for row in (*exiting, *entries) if row["ticket_status"] == "uncertain"]
    lost = [row for row in (*exiting, *entries)
            if row["ticket_status"] == "unconfirmed" and _session_over(row["submitted"], moment)]
    for row in exiting:
        if (row in lost or row in uncertain) and row["ticket"] not in _placing:
            _settle_unanswered(db, row, moment)
    exiting, entries = ([row for row in group if row not in lost and row not in uncertain] for group in (exiting, entries))
    # Rotate so a long list is covered over a few passes instead of starving its tail; due cancels go first.
    turn = int(moment.timestamp() // TRACK_SECONDS)
    entries = [row for row in entries if row["due"]] or entries
    if exiting and not turn % 2:
        entries = []
    if turn % UNCERTAIN_PASSES:
        uncertain = [row for row in uncertain
                     if (moment - datetime.fromisoformat(row["submitted"])).total_seconds() < UNCERTAIN_FAST]
    for group, limit, step in ((exiting, TRACK_LIMIT, turn * TRACK_LIMIT), (entries, 1, turn // 2 if exiting else turn),
                               (uncertain, 1, turn if turn % UNCERTAIN_PASSES else turn // UNCERTAIN_PASSES)):
        start = step % len(group) if len(group) > limit else 0
        for row in (group[start:] + group[:start])[:limit]:
            try:
                with webull.priority(webull.PROTECTIVE):
                    _track(db, row, moment)
            except Exception:
                logging.getLogger(__name__).warning("Checking a working Webull order failed", exc_info=True)


def _track(db, row, moment):
    from . import paper_automation as pa

    selling = row["status"] == "exiting"
    age = (moment - datetime.fromisoformat(row["submitted"])).total_seconds()
    if row["ticket_status"] not in (*TERMINAL_ORDER_STATUSES, "uncertain") and (
            age >= pa.exit_ttl(row["exit_reason"]) if selling else row["due"]):
        cancel_order(db, row["book"], row["ticket"])
    # Whatever the cancel replied, the position is released only once Webull reports the order finished.
    status = check_order(db, row["book"], row["ticket"])
    if not (selling and status == "missing" and row["ticket_status"] == "unconfirmed") or row["ticket"] in _placing:
        return      # a PLACE request that is still queued or in flight can yet create the order
    if age >= UNCONFIRMED_SECONDS:
        with transaction(db) as c:
            pa._alert(c, row["id"], "exit_unconfirmed", "Webull never confirmed this sell order. It may still execute, so "
                      "no second sell is sent this session. Check the paper account.", moment)


UNCONFIRMED_SECONDS = 60


def _session_over(submitted, moment):
    """True from the first regular open after an order was sent. Every order here is DAY, so by then it can no longer be
    working, whatever happened to its reply. It may still have filled before that."""
    from .run_pause import _sessions
    submitted = datetime.fromisoformat(submitted)
    return any(submitted < opened <= moment for opened, _ in _sessions(submitted, moment))


def _settle_unanswered(db, row, moment):
    """An unanswered SELL of an earlier session, or one that ended without a certain quantity. Holdings cannot prove what
    it sold, because a purchase can hide a sale, so only Webull's own report of the order (see order_outcome) settles it.
    Until then the units it could have sold are never sold again. An account that agrees it holds nothing ends the
    position."""
    from . import paper_automation as pa, standing
    with transaction(db) as c:
        link = linked(c, row["book"])
        data = json.loads(link["snapshot"]) if link else {}
        seen = data.get("positions_at")
        ticket = c.execute("""SELECT t.status, t.qty FROM automation_positions p JOIN tickets t ON t.id=p.exit_ref
                              WHERE p.id=? AND p.status='exiting' AND t.id=?""", (row["id"], row["ticket"])).fetchone()
        if not ticket or ticket["status"] not in ("unconfirmed", "uncertain"):
            return      # a report settled it since the tracker listed it
        if not seen or not (ticket["status"] == "uncertain"
                            or _session_over(row["submitted"], datetime.fromisoformat(seen))) \
                or remote_order_open(data, row["code"], row["instrument"] == "option") \
                or any(order["ref"] == row["ticket"]
                       and awaited_outcome(c, row["book"], order, ticket["qty"])[1].kind != "uncertain"
                       for order in data["broker_orders"]):
            return
        if not any(D(str(p["shares"])) for p in data["position_details"] if p["symbol"] == row["code"]):
            if pa.reads_agree(c, row["id"], 0, seen) and pa._update(
                    c, row["id"], "exiting", status="closed", closed_at=pa.stamp(moment),
                    note="Nothing is left in the account; Webull never reported the result of the last sell order."):
                pa.write_off_unanswered(c, row["id"])
                closed = c.execute("SELECT run, entry_strategy FROM automation_positions WHERE id=?", (row["id"],)).fetchone()
                standing.review_stops(c, closed["run"], closed["entry_strategy"], moment)
                pa._clear_exit_dispatch(c, row["id"])
            return
        pa.shelve_unanswered_sell(c, row["id"], moment)


async def _every(seconds, work, db):
    while True:
        try:
            await asyncio.to_thread(work, db)
        except Exception:
            logging.getLogger(__name__).warning("Webull order monitor pass failed", exc_info=True)
        await asyncio.sleep(seconds)


async def monitor(db):
    """The full poll and the order tracker run side by side, so a slow account read never delays an exit."""
    await asyncio.gather(_every(30, poll, db), _every(TRACK_SECONDS, track_orders, db))


def payload(code,option,side,qty,price,ref,hours=order_hours.REGULAR):
    order=dict(client_order_id=ref,combo_type="NORMAL",order_type="LIMIT",limit_price=str(price),quantity=str(qty),
               side=side,time_in_force="DAY",entrust_type="QTY",instrument_type="EQUITY",market="US",symbol=code,
               support_trading_session=order_hours.WEBULL[hours])
    if option:
        spec=options.contract(code)
        order.pop("support_trading_session")
        order.update(instrument_type="OPTION",symbol=spec["underlying"],option_strategy="SINGLE",
            legs=[dict(side=side,quantity=str(qty),symbol=spec["underlying"],strike_price=str(spec["strike"]),
                       option_expire_date=spec["expiry"],instrument_type="OPTION",option_type=spec["kind"],market="US")])
    return order


def _child_ref(ref, suffix):
    if not isinstance(ref, str) or not ref:
        raise ValueError("A client order reference is required.")
    return ref[:32-len(suffix)] + suffix


def _positive_price(value, name):
    try:
        price = D(str(value))
    except Exception:
        raise ValueError(f"Invalid {name}.") from None
    if not price.is_finite() or price <= 0:
        raise ValueError(f"Invalid {name}.")
    return str(price)


def oco_payload(code, side, qty, take_profit, stop_loss, ref):
    """Build an equity OCO close payload without account identifiers or I/O."""
    if side not in ("BUY", "SELL") or type(qty) is not int or qty < 1:
        raise ValueError("Invalid OCO side or quantity.")
    take = payload(code,False,side,qty,_positive_price(take_profit,"take-profit price"),_child_ref(ref,"-tp"))
    take["combo_type"] = "OCO"
    stop = payload(code,False,side,qty,_positive_price(stop_loss,"stop-loss price"),_child_ref(ref,"-sl"))
    stop.update(combo_type="OCO",order_type="STOP_LOSS",stop_price=stop.pop("limit_price"))
    return {"client_combo_order_id": ref[:32], "new_orders": [take, stop]}


def otoco_payload(code, side, qty, entry, take_profit, stop_loss, ref):
    """Build an equity entry plus server-side OCO exits without performing I/O."""
    if side != "BUY" or type(qty) is not int or qty < 1:
        raise ValueError("OTOCO currently supports long equity entries only.")
    master = payload(code,False,side,qty,_positive_price(entry,"entry price"),_child_ref(ref,"-en"))
    master["combo_type"] = "MASTER"
    exits = oco_payload(code,"SELL",qty,take_profit,stop_loss,ref)["new_orders"]
    for order in exits:
        order["combo_type"] = "OTOCO"
    return {"client_combo_order_id": ref[:32], "new_orders": [master, *exits]}


def bracket_payload(code, option, side, qty, entry, ref, bracket):
    """Validate and build an explicit OCO or OTOCO Webull paper payload."""
    if option:
        raise ValueError("Webull OCO/OTOCO brackets support equities only.")
    if not isinstance(bracket, dict):
        raise ValueError("Bracket settings must be an object.")
    kind = str(bracket.get("kind", "OTOCO")).upper()
    take_profit, stop_loss = bracket.get("take_profit"), bracket.get("stop_loss")
    if kind == "OTOCO":
        return otoco_payload(code,side,qty,entry,take_profit,stop_loss,ref)
    if kind == "OCO":
        return oco_payload(code,side,qty,take_profit,stop_loss,ref)
    raise ValueError("Bracket kind must be OCO or OTOCO.")


def check_job(c,job,book):
    if not job:
        return
    r=c.execute("""SELECT j.status,j.cutoff,r.enabled,r.paused_at FROM paper_automation_jobs j JOIN paper_automation_runs r
                   ON r.id=j.run_id WHERE j.id=? AND j.book=?""",(job,book)).fetchone()
    if not r or not r["enabled"] or r["paused_at"] or r["status"]!="routing" or datetime.now(UTC)-datetime.fromisoformat(r["cutoff"])>MAX_DECISION_AGE:
        raise ValueError("Stopped or expired before submission.")


def _check_automation_order(c, job, book, code, option, side, qty, quote=None, *, price=None):
    from . import paper_automation as pa

    if not job:
        return None
    check_job(c, job, book)
    row = c.execute("SELECT * FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()
    from . import scanner_exit
    target = scanner_exit.target_for_job(c, job)
    if target is not None:
        owned = scanner_exit.owned(c, row, "option", code, target=target) if option and side == "SELL" else None
        if owned is None or owned["quantity"] != qty:
            raise ValueError("Scanner exit ownership changed before the fill.")
        if not pa._live_option_quote(quote, pa.datetime.now(UTC)):
            raise ValueError("Scanner exit requires a fresh option bid.")
        return row
    snapshot = pa._snapshot(c, row["snapshot_id"])
    allowed = (snapshot or {}).get("facts", {}).get("allowed_order")
    instrument = "option" if option else "stock"
    if not allowed or (allowed["action"], allowed["code"], allowed["instrument"]) != (
            side.lower(), code, instrument) or qty > allowed["max_quantity"] or allowed["position_id"]:
        raise ValueError("Submission exceeds the frozen Python order authorization.")
    if side == "SELL":
        if pa._book_entry_position(c, book, row["symbol"]):
            raise ValueError("Managed exposure must be closed by the position's exit engine.")
        return row
    cfg = pa._entry_cfg(pa._settings(c, row["run_id"]), snapshot["facts"], connection=c,
                        run_id=row["run_id"], symbol=row["symbol"], interval=row["interval"])
    moment = pa.datetime.now(UTC)
    refusal = (pa._entry_refusal(c, book, row["symbol"], job=row) or pa._selection_entry_refusal(c, row, snapshot["facts"])
               or pa._overnight_refusal(cfg) or pa._entry_time_refusal(cfg, moment))
    if price is not None:
        extra_stop_risk = None
        max_trade_risk_pct = None
        is_hr = bool(cfg and cfg.get("strategy") == pa.HIGH_RISK_INTRADAY_STRATEGY)
        if is_hr:
            o, _hr = pa._high_risk_sizing_settings(cfg, snapshot["facts"], pa.risk_level(c, book))
            max_trade_risk_pct = o["risk_pct"]
        if option:
            plan = snapshot["facts"].get("option_plan") or {}
            raw_exit_plan = plan.get("exit_plan")
            if raw_exit_plan:
                rebased_plan = pa._rebase(raw_exit_plan, "option", float(price))
                extra_stop_risk = max(0.0, float(price) - float(rebased_plan.stop_loss)) * qty * 100
            else:
                extra_stop_risk = float(price) * qty * 100
            if is_hr:
                link = linked(c, book)
                cur_eq = (json.loads(link["snapshot"]).get("value") if link
                          else (pa.portfolio_equity(c, book) or {}).get("equity"))
                if pa._small_portfolio_option_override_active(c, book, cur_eq, qty, plan):
                    max_trade_risk_pct = None
        elif is_hr:
            stop_dist = risk._num((snapshot["facts"].get("sizing") or {}).get("stop_distance"))
            extra_stop_risk = (stop_dist if stop_dist is not None else float(price)) * qty
        refusal = refusal or pa._position_size_refusal(
            c, book, price, qty, option=option, extra_stop_risk=extra_stop_risk,
            max_trade_risk_pct=max_trade_risk_pct,
        )
    if refusal:
        raise ValueError(refusal)
    if option:
        profile = pa._run_profile(cfg)
        data = (snapshot["facts"].get("option_plan") or {}).get("exit_plan")
        plan = risk.ExitPlan.from_dict(data) if data else None
        if profile and profile.horizon == "scalp":
            if plan is None or plan.premium_atr is None or (plan.time_cutoff and moment >= plan.time_cutoff):
                raise ValueError("The frozen scalp option exit plan is missing or past its cutoff.")
        expiry = options.contract(code)["expiry"]
        failures = risk.expiry_gate(expiry, moment)
        zero = risk.is_zero_dte(expiry, moment)
        if failures or (zero and not cfg["allow_0dte"]):
            raise ValueError(failures[0].message if failures else "0DTE entries are disabled.")
        session_window = pa._option_session_window(cfg, moment)
        if session_window and moment >= session_window[0]:
            raise ValueError(pa._entry_time_refusal(cfg, moment) or "Option entry is inside or past its session cutoff.")
        if not zero and cfg.get("option_expiry_cutoff") == "day_before":
            day_before_cut = risk.option_time_cutoff(expiry, mode="day_before", now=moment)
            if moment + pa.ENTRY_CUTOFF_LEAD >= day_before_cut.astimezone(UTC):
                raise ValueError("Option contract is within or past its 1-day-before-expiry flatten cutoff.")
        required_cutoff = pa._required_option_cutoff(cfg, expiry, moment)
        if plan is None:
            raise ValueError("The frozen option exit plan is missing.")
        if plan.time_cutoff is not None and moment >= plan.time_cutoff.astimezone(UTC):
            raise ValueError("The frozen option exit plan is past its flatten cutoff.")
        if required_cutoff is not None:
            if moment >= required_cutoff.astimezone(UTC):
                raise ValueError("The option's mandatory flatten cutoff has passed.")
            if plan.time_cutoff is None or plan.time_cutoff.astimezone(UTC) > required_cutoff.astimezone(UTC):
                raise ValueError("The frozen option exit plan misses a mandatory session or pre-expiry flatten cutoff.")
        limits = pa._tightened(risk.ZERO_DTE_LIMITS if zero else risk.OPTION_LIMITS, cfg["risk_overrides"])
        spot = pa._last_trade(c, row["symbol"])
        gates = risk.entry_gates(quote, now=moment, spot_time_ms=spot["source_time_ms"] if spot else None,
                                 limits=limits)
        if not gates.ok:
            raise ValueError("The current option quote failed entry gates: " + ", ".join(gates.codes))
        if profile and profile.horizon == "scalp":
            executable = risk._num(quote.get("ask"))
            stop = pa._rebase(plan, "option", executable).active_stop(executable)[0]
            if risk._num(quote.get("bid")) <= stop:
                raise ValueError("The current bid already touches the scalp option stop.")
    else:
        checked_qty, result = pa._live_stock_entry(c, row["symbol"], snapshot, cfg, risk.risk_level(c, book))
        if checked_qty < qty:
            raise ValueError(result if not checked_qty else "Current stock risk sizing is below the authorized order.")
    return row


def _same_underlying(code, ticker):
    return code == ticker or (code.startswith(ticker) and len(code) == len(ticker) + 15)


def refusal(error):
    """What Webull said about a paper order it clearly refused, without identifiers, or "" when it gave no reason."""
    words=_said(error)
    return f'Webull did not take this order. It says: "{words}"' if words else ""


def _said(error):
    if error.http_status not in (400,403,417):
        return ""
    try:
        body=json.loads(error.answer)
    except (ValueError,RecursionError):
        return ""
    words=body.get("message") if isinstance(body,dict) else None
    return " ".join(redaction.redact(words).split())[:200] if isinstance(words,str) else ""


class NoExecutableOptionBid(ValueError):
    """The local simulator cannot execute this protective sell against the observed market."""


def local_option_exit_bid(quote, as_of, quantity=1):
    from .paper_automation import _live_option_quote

    bid = risk._dec(quote.get("bid")) if _live_option_quote(quote, as_of) else None
    if bid is not None and quote.get("bid_size") is not None:
        units = risk._dec(quote["bid_size"])
        if units is None or units < quantity:
            return None
    return bid if bid is not None and bid > 0 else None


def submit(db,book,code,option,side,qty,limit,ref,job=None,bracket=None, *, protective=False,
           position_id=None,hours=order_hours.REGULAR, execution_quote=None, execution_as_of=None):
    """Submit one paper order. Its Webull calls go ahead of routine reads, protective SELLs first."""
    with webull.priority(webull.PROTECTIVE if protective else webull.ORDER):
        return _submit(db,book,code,option,side,qty,limit,ref,job,bracket,protective,position_id,hours,
                       execution_quote,execution_as_of)


def _limit_text(limit):
    return format(limit.normalize(),"f")


def _known_ticket(c,ref):
    """The ticket of this request ID. A manual local ticket is stored as ``ref|limit``: its price column holds the fill,
    so the requested limit lives in its ID."""
    return c.execute("SELECT * FROM tickets WHERE id=? OR (id>=? AND id<?)",(ref,ref+"|",ref+"}")).fetchone()


def _resubmitted(ticket,book,code,option,side,qty,limit,remote,manual,bracket):
    """A manual retry with the same request ID gets the stored outcome, never a second order."""
    if not manual:
        raise ValueError("Already submitted. Check history.")
    asked=ticket["id"].partition("|")[2] or (_limit_text(D(ticket["price"])) if remote else None)
    if (ticket["book"],ticket["code"],ticket["side"],ticket["qty"])!=(book,code,side,qty) or ticket["job"] or (
            asked not in (None,_limit_text(limit))) or option!=(len(code)>15) or bracket is not None:
        raise ValueError("That request ID belongs to a different order.")
    price="limit "+ticket["price"]+". Check sandbox history." if remote else "at "+ticket["price"]
    return ticket["status"],f"Already received, not sent again · {side} {qty} {code} {price}"


def _submit(db,book,code,option,side,qty,limit,ref,job,bracket,protective,position_id,hours,
            execution_quote=None,execution_as_of=None):
    if side not in ("BUY","SELL") or type(qty)!=int or qty<1 or not limit.is_finite() or limit<=0:
        raise ValueError("Invalid side, quantity or limit.")
    if hours!=order_hours.REGULAR and (hours not in order_hours.WEBULL or option or job or protective or bracket is not None):
        raise ValueError("Options trade in regular hours only." if option else
                         "Only a stock order of your own can trade outside regular hours.")
    with (nullcontext() if protective else symbol_order_lock(book,code,option)):
        with transaction(db) as c:
            remote=bool(linked(c,book))
            if remote and job:
                from . import scanner_exit
                if scanner_exit.target_for_job(c, job) is not None:
                    raise ValueError("Scanner exits require a verified local paper position.")
            if not c.execute("SELECT 1 FROM paper_portfolios WHERE id=?",(book,)).fetchone():
                raise ValueError("Choose a paper portfolio.")
            manual,asked=job is None and not protective,ref
            known=_known_ticket(c,ref)
            if known:
                return _resubmitted(known,book,code,option,side,qty,limit,remote,manual,bracket)
        if not option and len(code)>15:
            raise ValueError("Invalid equity symbol.")
        q = None
        if option and not protective:
            spec=options.contract(code)
            if not any(r["symbol"]==code for r in options.listed(spec["underlying"],option_symbols=code)):
                raise ValueError("Standard contract unavailable.")
            q=options.quotes(db,[code]).get(code)
            if not q:
                raise ValueError("No option quote.")
            price=options.executable(q,side)
        elif option and protective and not remote:
            as_of = execution_as_of or datetime.now(UTC)
            expiry = options.contract(code)["expiry"]
            bounds = trading_bounds(as_of.astimezone(UTC), "RTH")
            open_now = bounds and bounds[0] <= as_of < bounds[1] and as_of.astimezone(EASTERN).date().isoformat() <= expiry
            price = local_option_exit_bid(execution_quote, as_of, qty) if open_now else None
            if side != "SELL" or price is None or price < limit:
                raise NoExecutableOptionBid("A current option bid must cross the protective sell limit.")
            if price.as_tuple().exponent > -2:
                price = price.quantize(D(".01"))
        if not remote:
            if manual:
                ref=f"{ref}|{_limit_text(limit)}"
            if bracket is not None:
                raise ValueError("Webull brackets require a linked Webull paper account.")
            if not option:
                raise ValueError("Use the local stock order ticket.")
            if (price>limit if side=="BUY" else price<limit):
                raise ValueError("Limit did not cross the displayed market. No resting order was created.")
            if job and side == "BUY":
                _standing_entry_check(db, book, job)
                _warm_entry_returns(db, book, job)
            with transaction(db) as c:
                if linked(c, book):
                    raise ValueError("The paper venue changed before the fill.")
                known=_known_ticket(c,asked)
                if known:       # the same request ID on another instrument may have filled since the first check
                    return _resubmitted(known,book,code,option,side,qty,limit,remote,manual,bracket)
                row_job = _check_automation_order(c, job, book, code, option, side, qty, q, price=price)
                cash=D(c.execute("SELECT cash FROM paper_accounts WHERE id=?",(book,)).fetchone()[0])
                row=c.execute("SELECT qty,basis FROM contracts WHERE book=? AND code=?",(book,code)).fetchone()
                held,basis=(row[0],D(row[1])) if row else (0,D(0))
                cost=price*100*qty
                if side=="BUY":
                    if cash<cost:
                        raise ValueError("Insufficient cash for the premium.")
                    cash,held,basis=cash-cost,held+qty,basis+cost
                else:
                    if held<qty:
                        raise ValueError("Insufficient contracts. Short writing is disabled.")
                    left=basis*(held-qty)/held
                    sold_at,gain=now(),cost-(basis-left)
                    cash,basis,held=cash+cost,left,held-qty
                if held:
                    c.execute("INSERT OR REPLACE INTO contracts VALUES (?,?,?,?,?,?)",
                              (book,code,held,str(basis),(q or {}).get("bid") or str(price),
                               datetime.fromtimestamp(q["time"]/1000,UTC).isoformat() if q else now()))
                else:
                    c.execute("DELETE FROM contracts WHERE book=? AND code=?",(book,code))
                c.execute("UPDATE paper_accounts SET cash=? WHERE id=?",(str(cash),book))
                if side=="SELL":
                    option_sale(c,book,code,ref,gain=gain,price=price,held=held,basis=basis,at=sold_at)
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",(ref,book,code,side,qty,str(price),"filled",now(),job))
                if position_id and not c.execute("""UPDATE automation_positions SET exit_ref=?
                        WHERE id=? AND book=? AND code=? AND status='exiting' AND exit_ref IS NULL
                        AND json_extract(sizing,'$.exit_dispatch_ref')=?""",
                        (ref, position_id, book, code, ref)).rowcount:
                    raise ValueError("The protective position claim is unavailable.")
                if row_job and side == "SELL":
                    c.execute("""UPDATE automation_positions SET exit_ref=? WHERE status='exiting'
                                 AND id=(SELECT position FROM scanner_exit_targets WHERE job=?)""", (ref, job))
                if row_job and side == "BUY":
                    from .paper_automation import _reserve_routed_position
                    if not _reserve_routed_position(c, row_job["run_id"], job):
                        raise ValueError("A protective exit plan is required for this entry.")
                return "filled",f"{side} {qty} {code} at {price}"
        turn=buy_turn(db,book)
        committed=_committed_buys(db,book,ref) if side=="BUY" else 0
        key,data=refresh(db,book)
        held=sum(D(str(x["shares"])) for x in data["position_details"] if x["symbol"]==code)
        power=min(D(data["cash"]),D(data["option_power" if option else "buying_power"]))-committed
        matching_orders = [order for order in data.get("broker_orders", ()) if order["code"] == code
                           and order_outcome(order).kind == "working"]
        if remote_order_open(data,code,option) and (
                not protective or not matching_orders or any(order["side"] != "BUY" for order in matching_orders)):
            raise ValueError("Resolve the outstanding Webull order for this instrument before submitting another.")
        if side=="SELL" and held<qty:
            raise ValueError("Insufficient Webull holdings.")
        if side=="BUY" and power<limit*qty*(100 if option else 1):
            raise ValueError("Insufficient Webull paper buying power.")
        order_body = (bracket_payload(code,option,side,qty,limit,ref,bracket)
                      if bracket is not None else {"new_orders":[payload(code,option,side,qty,limit,ref,hours)]})
        body=json.dumps(dict(account_id=key,**order_body),separators=(",", ":")).encode()
        try:
            preview=sandbox("orders/preview",{},body)
        except webull.WebullError as e:
            if manual and (words:=refusal(e)):      # a preview never places anything, so this order is certainly not sent
                raise ValueError(words) from None
            raise
        if not isinstance(preview,dict) or "estimated_cost" not in preview:
            raise ValueError("Webull preview did not confirm estimated cost.")
        if option and side == "BUY" and job:
            q = options.quotes(db, [code]).get(code)
            if not q or D(str(q.get("ask") or 0)) > limit:
                raise ValueError("The current option ask does not cross the checked limit.")
        dispatch, words = entry_dispatch_lock(db,book) if job and side == "BUY" else nullcontext(), ""
        spending = _spend(db,book,ref,key,option,limit*qty*(100 if option else 1),turn) if side=="BUY" else nullcontext()
        with spending, dispatch:
            if job and side == "BUY":
                _standing_entry_check(db, book, job)
                _warm_entry_returns(db, book, job)
            with transaction(db) as c:
                row_job = _check_automation_order(c,job,book,code,option,side,qty,q,price=limit)
                link = linked(c,book)
                if not link or link["fingerprint"]!=sha256(key.encode()).hexdigest():
                    raise ValueError("The linked paper account changed.")
                known = _known_ticket(c,asked)
                if known:
                    return _resubmitted(known,book,code,option,side,qty,limit,remote,manual,bracket)
                if protective:
                    previous = c.execute("""SELECT 1 FROM tickets WHERE book=? AND code=? AND side='SELL'
                        AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')
                        AND id NOT IN (SELECT json_extract(value,'$.ref') FROM automation_positions p,
                                       json_each(p.sizing,'$.exit_uncertain') WHERE p.id=?)""",
                                         (book,code,position_id)).fetchone()    # units set aside for an ended order
                else:
                    previous = unresolved_ticket(c,book,code)
                if previous:
                    raise ValueError("Previous Webull submission for this instrument is unresolved. Check sandbox history.")
                if row_job and side == "BUY":
                    ticker = row_job["symbol"]
                    current = json.loads(link["snapshot"])
                    for view in (data, current):
                        if any(D(str(p["shares"])) > 0 and _same_underlying(p["symbol"], ticker)
                               for p in view.get("position_details", ())) or any(
                                _same_underlying(key_code, ticker) for _, key_code in view.get("open_order_keys", ())):
                            raise ValueError("Webull paper already has exposure or an open order on this ticker.")
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                          (ref,book,code,side,qty,str(limit),"preparing",now(),job))
                if position_id and not c.execute(
                    """UPDATE automation_positions SET exit_ref=? WHERE id=? AND book=? AND code=?
                       AND status='exiting' AND exit_ref IS NULL
                       AND json_extract(sizing,'$.exit_dispatch_ref')=?""", (ref, position_id, book, code, ref)
                ).rowcount:
                    raise ValueError("The protective position claim is unavailable.")
                if row_job and side == "BUY":
                    from .paper_automation import _reserve_routed_position
                    if not _reserve_routed_position(c, row_job["run_id"], job):
                        raise ValueError("A protective exit plan is required for this entry.")
            # Preparing is provably pre-dispatch. Unconfirmed keeps the durable fence from here on, and while the ref is
            # in _placing the request is still queued or in flight; after that its outcome is unknown.
            _placing.add(ref)
            try:
                with transaction(db) as c:
                    if not c.execute("UPDATE tickets SET status='unconfirmed' WHERE id=? AND status='preparing'",
                                     (ref,)).rowcount:
                        raise ValueError("Webull ticket is no longer pending dispatch.")
                try:
                    reply=sandbox("orders/place",{},body)
                    status="submitted" if reply else "unconfirmed"
                except webull.WebullError as e:
                    # Only an unsent request or a definite refusal frees the instrument.
                    status="rejected" if not e.sent or e.http_status in NOT_TAKEN else "unconfirmed"
                    words=refusal(e) if manual else ""
                with transaction(db) as c:
                    c.execute("UPDATE tickets SET status=? WHERE id=? AND status='unconfirmed'",(status,ref))
            finally:
                _placing.discard(ref)
        label = " bracket" if bracket is not None else ""
        when = "" if hours == order_hours.REGULAR else " · "+order_hours.NAMES[hours]
        return status,f"Webull paper · {side} {qty} {code}{label} limit {limit}{when}. {words or 'Check sandbox history.'}"


def _warm_entry_returns(db, book, job):
    """AS-12: the cluster check inside the submission transaction reads the day's cached daily returns. After a restart
    that cache is empty, so fill it on a reader first; otherwise the recheck falls back to the curated groups."""
    from . import paper_automation as pa
    try:
        with pa._reader(Path(db)) as connection:
            row = connection.execute("SELECT symbol FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()
    except sqlite3.Error:
        return
    if row:
        pa._warm_returns(Path(db), book, row[0])


def _standing_entry_check(db, book, job):
    from . import standing
    with transaction(db) as c:
        row = c.execute("SELECT * FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()
        refusal = standing.entry_refusal(c, book, datetime.now(UTC), job=row)
    if refusal:
        raise ValueError(refusal)
