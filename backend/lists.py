"""Local watchlists and opening balances from holdings exports."""
from contextlib import closing, contextmanager
import csv
import io
import json
from pathlib import Path
import re
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import uuid4, UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .paper import transaction, stamp
from . import auth
from .workspace import Name

router = APIRouter()
TICKER = re.compile(r"[A-Z][A-Z0-9.-]{0,15}")


def number(value):
    raw = (value or "").strip().replace("$", "").replace(",", "")
    if raw in ("", "--", "N/A"):
        return None
    try:
        amount = Decimal("-" + raw[1:-1] if raw.startswith("(") and raw.endswith(")") else raw)
        if not amount.is_finite() or abs(amount) > 10**12 or amount.as_tuple().exponent < -10:
            raise ValueError()
        return amount
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid numeric field.") from None


def parse_csv(data, portfolio=False, rejected=None, *, preserve_basis=False):
    """Rows and cash of a holdings or symbols CSV. The first invalid row raises, unless ``rejected`` is a list: it then
    collects ``{row, symbol, reason}`` for every invalid row and each returned row carries its own ``row`` number.
    ``preserve_basis`` keeps a cost the file states instead of deriving it from the value and the gain."""
    reader = csv.reader(io.StringIO(data.lstrip("\ufeff")), strict=True)
    header = [v.strip().lower() for v in next(reader, [])]
    if "symbol" not in header or len(set(header)) != len(header):
        raise ValueError("Use a CSV with a Symbol column and unique headings.")
    positions, cash = {}, Decimal(0)
    for line, fields in enumerate(reader, 2):
        if not any(f.strip() for f in fields):
            continue
        # The expanded broker export omits one field before the cost columns on equity rows.
        if len(fields) == len(header)-1 and "bofa rating" in header and "product class" in header:
            fields.insert(header.index("bofa rating"), "")
        if len(fields) != len(header):
            if rejected is None:
                raise ValueError(f"Row {line} has an unexpected column count.")
            symbol = fields[header.index("symbol")].strip().upper()[:16] if len(fields) > header.index("symbol") else ""
            rejected.append(dict(row=line, symbol=symbol, reason="Unexpected column count."))
            continue
        row = dict(zip(header, fields))
        symbol = row["symbol"].strip().upper()
        if not symbol and not row.get("quantity", "").strip():
            continue
        try:
            value = number(row.get("value $"))
            if row.get("product class", "").lower() == "cash" or symbol in ("990156937", "CASH"):
                if value is None or value < 0:
                    raise ValueError("Missing or negative cash.")
                cash += value
                continue
            if not TICKER.fullmatch(symbol) or symbol in positions:
                raise ValueError("Invalid or duplicate ticker.")
            qty, price = number(row.get("quantity")), number(row.get("price"))
            gain, basis = number(row.get("gain/loss $")), number(row.get("cost basis"))
            unit = number(row.get("unit cost"))
            if preserve_basis and basis is None and qty and unit is not None:
                basis = qty * unit
            stated = preserve_basis and basis is not None
            if value is None and qty and price is not None:
                value = qty * price
            if basis is None and value is not None and gain is not None:
                basis = value - gain
            if basis is None and qty and unit is not None:
                basis = qty * unit
            if gain is None and value is not None and basis is not None:
                gain = value - basis
            # Imports into an existing portfolio only: a file that creates one keeps its rule (value not negative).
            if (portfolio and rejected is not None and qty and qty > 0 and qty == int(qty)
                    and any(amount is not None and amount <= 0 for amount in (
                        price, value, value and (value / qty).quantize(Decimal("1E-8"))))):
                raise ValueError("Price must be above zero")
            if portfolio and (not qty or qty <= 0 or qty != int(qty) or value is None or value < 0
                              or basis is None or basis < 0):
                raise ValueError("Portfolio imports need positive whole shares, value and cost or gain/loss.")
            # Broker columns can refresh at different times. Preserve the displayed P/L.
            if value is not None and gain is not None and not stated:
                basis = value - gain
                if portfolio and basis < 0:
                    raise ValueError("Reported gain exceeds value.")
            positions[symbol] = dict(symbol=symbol, shares=qty, price=price, value=value, basis=basis, gain=gain)
            if rejected is not None:
                positions[symbol]["row"] = line
        except ValueError as exc:
            if rejected is None:
                raise ValueError(f"Row {line}: {exc}") from None
            rejected.append(dict(row=line, symbol=symbol[:16], reason=str(exc)))
    # No row of a repeated ticker can be trusted, so the valid one is refused too.
    for symbol in positions.keys() & {row["symbol"] for row in rejected or ()}:
        rejected.append(dict(row=positions.pop(symbol)["row"], symbol=symbol, reason="Invalid or duplicate ticker."))
    if rejected:
        rejected.sort(key=lambda row: row["row"])
    if not positions and not rejected or len(positions) + len(rejected or ()) > 500:
        raise ValueError("Include 1 to 500 distinct stocks.")
    return dict(rows=list(positions.values()), cash=cash)


def opening(db, book, data):
    parsed = parse_csv(data, True)
    now = stamp(datetime.now(UTC))
    cash = db.execute("SELECT cash FROM paper_accounts WHERE id=?", (book,)).fetchone()[0]
    gain = str(sum(row["gain"] for row in parsed["rows"]))
    for row in parsed["rows"]:
        symbol, qty, basis = row["symbol"], int(row["shares"]), str(row["basis"])
        db.execute("INSERT INTO opening_positions VALUES (?,?,?,?,?,?)",
                   (book, symbol, qty, basis, str(row["value"]), now))
        db.execute("""INSERT INTO paper_pnl
            (account_id,symbol,event,event_key,event_time,price_time,price,cash,shares,realized,unrealized,total)
            VALUES (?,?,'Opening balance',?,?,?,?,?,?,'0',?,?)""",
            (book,symbol,symbol,now,now,str(row["value"]/qty),cash,qty,gain,gain))
        if db.execute("SELECT symbol FROM paper_accounts WHERE id=?", (book,)).fetchone()[0] == symbol:
            db.execute("UPDATE paper_accounts SET shares=?,cost_basis=? WHERE id=?", (qty, basis, book))
        else:
            db.execute("INSERT INTO paper_positions VALUES (?,?,?,?)", (book, symbol, qty, basis))


class Upload(BaseModel):
    data: str = Field(max_length=2_000_000)
    portfolio: bool = False


@router.post("/api/import-preview")
def preview(upload: Upload):
    try:
        return parse_csv(upload.data, upload.portfolio)
    except (ValueError, csv.Error) as exc:
        raise HTTPException(422, str(exc)) from None


class ListEdit(BaseModel):
    name: Name
    tag: UUID | Literal["live"] | None = None
    symbols: list[str] = Field(max_length=500)
    data: str = Field(default="", max_length=2_000_000)
    id: UUID | None = None
    base: list[str] | None = Field(default=None, max_length=500)     # the tickers the editor started from


@contextmanager
def _reader(db_path):
    with closing(sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)) as db:
        db.row_factory = sqlite3.Row
        yield db


@router.get("/api/profiles/{profile}/fills")
def fills(profile: UUID, request: Request, after: int = -1):
    path = request.app.state.feed.db_path
    try:
        auth.require_profile_write(path, str(profile), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with _reader(path) as db:
        if after < 0:
            return {"cursor": db.execute("SELECT coalesce(max(id),0) FROM paper_pnl").fetchone()[0], "fills": []}
        rows = [dict(r) for r in db.execute("""
            SELECT p.id, b.name, o.side, o.quantity, o.symbol, f.price, f.executed_at,
                   CASE WHEN o.side='sell' THEN p.realized END AS cumulative_realized,
                   CASE WHEN o.side='sell' THEN coalesce((
                       SELECT prev.realized FROM paper_pnl prev
                       WHERE prev.account_id=p.account_id AND prev.id<p.id
                       ORDER BY prev.id DESC LIMIT 1
                   ), '0') END AS previous_realized
            FROM paper_pnl p JOIN paper_portfolios b ON b.id=p.account_id
            JOIN paper_orders o ON o.id=CAST(p.event_key AS INTEGER) AND o.account_id=b.id
            JOIN paper_fills f ON f.order_id=o.id
            WHERE b.profile_id=? AND p.event='Fill' AND p.id>? ORDER BY p.id LIMIT 100""", (str(profile), after))]
        for row in rows:
            current = row.pop("cumulative_realized")
            previous = row.pop("previous_realized")
            row["realized_pnl"] = str(Decimal(current) - Decimal(previous)) if current is not None else None
        return {"cursor": rows[-1]["id"] if rows else after, "fills": rows}


@router.get("/api/profiles/{profile}/watchlists")
def lists(profile: UUID, request: Request):
    path = request.app.state.feed.db_path
    try:   # G1: a protected profile's watchlists are private
        auth.require_profile_write(path, str(profile), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with _reader(path) as db:   # G13: a pure read never takes the writer lock
        return [dict(id=r["id"], name=r["name"], tag=r["tag"], rows=json.loads(r["items"]))
                for r in db.execute("SELECT * FROM watchlists WHERE owner=? ORDER BY name", (str(profile),))]


@router.post("/api/profiles/{profile}/watchlists")
def save(profile: UUID, item: ListEdit, request: Request):
    path = request.app.state.feed.db_path
    owner, key = str(profile), str(item.id or uuid4())
    try:
        auth.require_profile_write(path, owner, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with transaction(path) as db:
        if not db.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (owner,)).fetchone():
            raise HTTPException(404, "Unknown profile.")
        if item.tag and not db.execute("SELECT 1 FROM paper_portfolios WHERE id=? AND profile_id=?",
                                       (str(item.tag), owner)).fetchone():
            raise HTTPException(409, "Choose a portfolio belonging to this profile.")
        previous = db.execute("SELECT items FROM watchlists WHERE id=? AND owner=?", (key, owner)).fetchone()
        if item.id and not previous:
            raise HTTPException(404, "Unknown watchlist.")
        old = {r["symbol"]: r for r in json.loads(previous[0])} if previous else {}
        if previous and item.base is not None and set(item.base) != set(old):
            raise HTTPException(409, "This watchlist was changed in another window. Press Cancel, then edit it again.")
        rows = {s: old.get(s, dict(symbol=s)) for s in item.symbols}
        if item.data:
            for row in preview(Upload(data=item.data))["rows"]:
                rows[row["symbol"]] = row
        if not rows or len(rows) > 500 or not all(TICKER.fullmatch(s) for s in rows):
            raise HTTPException(422, "Enter 1 to 500 valid tickers.")
        db.execute("INSERT INTO watchlists VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                   "name=excluded.name,tag=excluded.tag,items=excluded.items",
                   (key, owner, item.name, item.tag and str(item.tag), json.dumps(list(rows.values()), default=str)))
    return {"id": key}


@contextmanager
def _rows(profile, watchlist_id, request):
    """The rows of one watchlist to change in place. One transaction reads and writes them, so two windows that each
    change a ticker cannot undo each other, as they would by sending the whole list."""
    path = request.app.state.feed.db_path
    key = (str(watchlist_id), str(profile))
    try:
        auth.require_profile_write(path, str(profile), request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with transaction(path) as db:
        found = db.execute("SELECT items FROM watchlists WHERE id=? AND owner=?", key).fetchone()
        if not found:
            raise HTTPException(404, "Unknown watchlist.")
        rows = json.loads(found[0])
        yield rows
        db.execute("UPDATE watchlists SET items=? WHERE id=? AND owner=?", (json.dumps(rows), *key))


@router.put("/api/profiles/{profile}/watchlists/{watchlist_id}/symbols/{symbol}", status_code=204)
def add_symbol(profile: UUID, watchlist_id: UUID, symbol: str, request: Request):
    symbol = symbol.upper()
    if not TICKER.fullmatch(symbol):
        raise HTTPException(422, "Enter a valid stock or ETF ticker.")
    with _rows(profile, watchlist_id, request) as rows:
        if any(row["symbol"] == symbol for row in rows):
            return
        if len(rows) >= 500:
            raise HTTPException(409, "This watchlist is full. It holds 500 tickers.")
        rows.append({"symbol": symbol})


@router.delete("/api/profiles/{profile}/watchlists/{watchlist_id}/symbols/{symbol}", status_code=204)
def remove_symbol(profile: UUID, watchlist_id: UUID, symbol: str, request: Request):
    with _rows(profile, watchlist_id, request) as rows:
        kept = [row for row in rows if row["symbol"] != symbol.upper()]
        if not kept:
            raise HTTPException(409, "A watchlist needs at least one ticker. Delete the whole list on the Watchlists page.")
        rows[:] = kept


@router.delete("/api/profiles/{profile}/watchlists/{watchlist_id}", status_code=204)
def delete_watchlist(profile: UUID, watchlist_id: UUID, request: Request):
    path = request.app.state.feed.db_path
    owner, key = str(profile), str(watchlist_id)
    try:
        auth.require_profile_write(path, owner, request.cookies.get(auth.COOKIE_NAME))
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    with transaction(path) as db:
        deleted = db.execute("DELETE FROM watchlists WHERE id=? AND owner=?", (key, owner)).rowcount
        if not deleted:
            raise HTTPException(404, "Unknown watchlist.")
