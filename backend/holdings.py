"""What one account holds now, in one shape for every kind of account (Prompt 92). Read-only, for display and review.

Paper portfolios (local, imported, or linked to Webull's paper account) come from SQLite. LIVE accounts come from the
registry when they are kept by hand, else from the broker's short-lived snapshot in memory. No order path uses this."""
import asyncio
from dataclasses import dataclass
import json
import math
import re

from . import live_accounts, venues
from .brokers.service import CONNECTED, get_service

CONTRACT = re.compile(r"[A-Z0-9.]{1,6}\s*\d{6}[CP]\d{8}")


@dataclass(frozen=True)
class Holding:
    symbol: str
    kind: str                       # "stock" (funds too), "option" or "other"
    quantity: float                 # shares or contracts, negative when short
    cost: float | None = None       # what was paid for all of it, negative when short
    value: float | None = None      # at the last price the account knows


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    holdings: tuple[Holding, ...] = ()
    cash: float | None = None
    automated: bool = False         # an automation run trades it
    note: str = ""                  # what is missing here, and why
    readable: bool = True


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _stock(symbol):
    return str(symbol or "").strip().upper().replace("/", ".")


def _merged(items):
    """One entry for each symbol. A cost or value that is unknown for a part is unknown for the whole."""
    found = {}
    for item in items:
        if not item.quantity:
            continue
        old = found.get((item.kind, item.symbol))
        if old:
            item = Holding(item.symbol, item.kind, old.quantity + item.quantity,
                           None if None in (old.cost, item.cost) else old.cost + item.cost,
                           None if None in (old.value, item.value) else old.value + item.value)
        found[item.kind, item.symbol] = item
    return tuple(item for item in found.values() if item.quantity)


def together(accounts):
    return _merged(item for account in accounts for item in account.holdings)


def as_one(accounts, name):
    """Several accounts looked at together. One that could not be read is named in the note."""
    if len(accounts) == 1:
        return accounts[0]
    known = [one for one in accounts if one.readable]
    note = " ".join(one.note for one in accounts if one.note)
    cash = None if any(one.cash is None for one in known) else sum(one.cash for one in known)
    return Account("all", name, together(known), cash, any(one.automated for one in known),
                   note or ("" if known else "There is no LIVE account yet."), bool(known))


# ---------------------------------------------------------------------------- paper

def paper(c, book, name=""):
    """One paper portfolio, read with the caller's connection (rows by name)."""
    automated = venues.exists(c, "paper_automation_runs") and c.execute(
        "SELECT 1 FROM paper_automation_runs WHERE enabled=1 AND replay_start IS NULL AND book=?", (book,)).fetchone()
    cash = _number(c.execute("SELECT cash FROM paper_accounts WHERE id=?", (book,)).fetchone()["cash"])
    linked = venues.linked(c, book)
    if linked:
        data, items = json.loads(linked["snapshot"] or "{}"), []
        for row in data.get("position_details") or ():
            option = row.get("instrument") == "OPTION"
            items.append(Holding(str(row["symbol"]) if option else _stock(row["symbol"]), "option" if option else "stock",
                                 _number(row.get("shares")) or 0, _number(row.get("basis")), _number(row.get("value"))))
        cash = _number(data.get("cash")) if data else cash
        return Account(book, name, _merged(items), cash, bool(automated))
    items = [Holding(_stock(row["symbol"]), "stock", row["shares"], _number(row["cost_basis"])) for row in c.execute(
        """SELECT symbol, shares, cost_basis FROM paper_accounts WHERE id=? AND shares<>0
           UNION ALL SELECT symbol, shares, cost_basis FROM paper_positions WHERE account_id=? AND shares<>0""", (book, book))]
    for row in c.execute("SELECT code, qty, basis, mark FROM contracts WHERE book=? AND qty<>0", (book,)):
        mark = _number(row["mark"])
        items.append(Holding(row["code"], "option", row["qty"], _number(row["basis"]),
                             None if mark is None else mark * 100 * row["qty"]))
    return Account(book, name, _merged(items), cash, bool(automated))


# ---------------------------------------------------------------------------- LIVE

def _position(row):
    """A broker's position as a holding, or None when it states no quantity."""
    quantity = (_number(row.long_quantity) or 0) - (_number(row.short_quantity) or 0)
    if not quantity:
        return None
    option = row.asset_type == "option" or bool(row.legs) or bool(CONTRACT.fullmatch(str(row.symbol or "").upper()))
    units = (_number(row.multiplier) or 100) if option else 1
    value, average, gain = _number(row.market_value), _number(row.average_price), _number(row.open_pnl)
    cost = average * quantity * units if average is not None and not row.legs else None
    if cost is None and None not in (value, gain):
        cost = value - gain
    name = str(row.symbol or row.underlying or "Unnamed position").strip().upper()
    return Holding(name if option else _stock(name), "option" if option else "stock", quantity, cost, value)


async def live(db, profile, account="all"):
    """The LIVE accounts of a profile, or one of them. ``LookupError`` for one that is not there or archived."""
    def registry():
        rows = [row for row in live_accounts.accounts(db, profile)["accounts"] if row["status"] == "active"]
        rows = [row for row in rows if account in ("all", row["id"])]
        by_hand = {row["id"]: live_accounts.held(db, profile, row["id"]) for row in rows if row["kind"] == "manual"}
        return rows, by_hand, live_accounts.scope(db, profile)
    rows, by_hand, scope = await asyncio.to_thread(registry)
    if not rows and account != "all":
        raise LookupError("LIVE account not found.")
    providers = {row["provider"] for row in rows if row["kind"] == "broker"}
    snapshots = {one.provider: one for one in await get_service().snapshots(
        {provider: linked for provider, linked in scope.items() if provider in providers})} if providers else {}
    return [_by_hand(row, *by_hand[row["id"]]) if row["kind"] == "manual" else _broker(row, snapshots.get(row["provider"]))
            for row in rows]


def _by_hand(row, held, cash):
    # Without a stored price the registry counts a holding at its cost. That is no value here: its gain is not known.
    return Account(row["id"], row["name"], _merged(
        Holding(item["instrument"], "option" if item["asset_type"] == "option" else "stock", _number(item["quantity"]) or 0,
                _number(item["cost_basis"]), _number(item["value"]) if item["source"] == "mark" else None) for item in held), _number(cash))


def _broker(row, snapshot):
    found = next((one for one in snapshot.accounts if one.account.fingerprint == row["fingerprint"]), None) if snapshot else None
    if found is None or found.positions is None:
        section = found.sections["positions"] if found else snapshot
        why = section.message if section is not None and section.message else "Its brokerage is not connected."
        return Account(row["id"], row["name"], note=f"{row['name']} could not be read. {why}", readable=False)
    notes = []
    if not found.positions.complete:
        notes.append(f"The broker did not list every position of {row['name']}.")
    if found.sections["positions"].state not in CONNECTED:
        notes.append(f"The positions of {row['name']} are from an earlier read.")
    return Account(row["id"], row["name"], _merged(filter(None, map(_position, found.positions.rows))),
                   _number(found.balances.cash) if found.balances else None, note=" ".join(notes))
