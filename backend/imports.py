"""Replace, update or append a paper portfolio's holdings or a watchlist's symbols from a CSV (Prompt 87, B-be).

A preview computes the whole change on a read-only connection and stores nothing but its parsed rows in memory. Apply
recomputes it, then commits in one short write transaction after checking that nothing changed since the preview. A
changed holding is an in-kind external flow at its session mark or file price: never an order, a fill or realized P&L.
Paper only: the routes accept a paper portfolio id or a watchlist id, never a live account id."""
from collections import OrderedDict
from contextlib import closing
import csv
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import sqlite3
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth, option_chain, standing, venues
from .lists import parse_csv
from .overview import latest_mark
from .paper import _last_trade, holdings, stamp, transaction
from .timeframes import EASTERN
from .workspace import _position_details, _trading_day_bounds, import_anchors, market_price

router = APIRouter()
PREVIEW_SECONDS = 15 * 60
MAX_PREVIEWS = 64
MAX_LIST = 500
GONE = "This preview expired or was already used. Preview the file again."
MOVED = "Market prices kept changing while this import was being applied, so nothing was changed. Apply it again."
APPLY_ATTEMPTS = 3
STALE = "The {} changed since this preview. Preview the file again."
NUMBERS = ("shares", "price", "value", "basis", "gain")
_previews, _lock = OrderedDict(), Lock()

# Guard reads that run inside the write transaction. Each uses a partial or narrow index, never a history scan.
NEWEST_ORDER = "SELECT coalesce(max(id),0) FROM paper_orders WHERE account_id=?"
ORDERS = "SELECT DISTINCT symbol FROM paper_orders WHERE account_id=? AND status='pending'"
TICKETS = """SELECT DISTINCT code FROM tickets WHERE book=?
    AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')"""
MANAGED = """SELECT DISTINCT symbol FROM automation_positions WHERE book=?
    AND status IN ('pending','open','exiting','error')"""
LAST_BATCH = {kind: f"SELECT id FROM import_batches WHERE {column}=? ORDER BY applied_at DESC, rowid DESC LIMIT 1"
              for kind, column in (("portfolio", "book"), ("watchlist", "watchlist"))}
LAST_FILLS = "SELECT code, ref FROM scanner_last_fill WHERE book=? AND instrument='stock' ORDER BY code"
LATEST_EVENTS = (
    """SELECT max(f.executed_at) FROM scanner_last_fill l JOIN paper_fills f ON f.order_id=CAST(l.ref AS INTEGER)
       WHERE l.book=? AND l.instrument='stock'""",
    "SELECT max(applied_at) FROM portfolio_adjustments WHERE book=?",
    "SELECT started_at FROM standing_portfolio_days WHERE book=? ORDER BY session DESC LIMIT 1")


class PricesMoved(Exception):
    """A market price the valuation used changed before the write lock was taken. Nothing was written."""


class Preview(BaseModel):
    mode: Literal["replace", "update", "append"]
    data: str = Field(max_length=2_000_000)


class Apply(BaseModel):
    preview_id: str = Field(max_length=64)
    confirm: str | None = Field(default=None, max_length=200)


def _text(value):
    return format(value, "f")


def _version(db, kind, target, state):
    batch = db.execute(LAST_BATCH[kind], (target,)).fetchone()
    return sha256(json.dumps([state, batch and batch[0]]).encode()).hexdigest()


def _diff(mode, current, rows, rejected, same, managed=(), working=()):
    """Sort CSV rows into the five groups. ``managed`` and ``working`` map protected symbols to a reason. Returns the
    groups and the reasons the import cannot be applied at all: a replacement is refused rather than left incomplete."""
    groups = dict(added=[], modified=[], removed=[], unchanged=[], rejected=[dict(r) for r in rejected])
    blockers = []
    managed, working = dict(managed), dict(working)
    protected = {symbol: " ".join(reasons[symbol] for reasons in (managed, working) if symbol in reasons)
                 for symbol in {**managed, **working}}
    for row in rows:
        row = dict(row)
        symbol, held = row["symbol"], current.get(row["symbol"])
        item = dict(row=row.pop("row"), symbol=symbol, before=held, after=row)
        if mode == "append" and held is not None:
            groups["rejected"].append({**item, "reason": "Already held. Use update to change it."})
        elif held is not None and same(held, row):
            groups["unchanged"].append({**item, "after": held})
        elif symbol in protected:
            groups["rejected"].append({**item, "reason": protected[symbol]})
            if mode == "replace" and symbol in working:
                blockers.append(working[symbol])
        else:
            groups["added" if held is None else "modified"].append(item)
    if mode == "replace":
        if rejected:
            lines = ", ".join(str(r["row"]) for r in rejected[:10]) + (" and more" if len(rejected) > 10 else "")
            blockers.insert(0, f"Fix or remove the invalid rows first (row {lines}). A replacement needs every row.")
        listed = {row["symbol"] for row in rows} | {row["symbol"] for row in rejected}
        for symbol in current:
            if symbol in listed:
                continue
            item = dict(row=None, symbol=symbol, before=current[symbol], after=None)
            if symbol in protected:
                groups["unchanged"].append({**item, "after": current[symbol], "reason": protected[symbol]})
                if symbol not in managed:       # automation keeps its own holding whatever orders are working
                    blockers.append(working[symbol])
            else:
                groups["removed"].append(item)
    if not blockers and not any(groups[key] for key in ("added", "modified", "removed")):
        blockers.append("This file changes nothing.")
    return groups, blockers


# ---------------------------------------------------------------------------- portfolios

def _portfolio(db, book):
    found = db.execute("""SELECT p.name, p.profile_id, a.symbol, a.cash FROM paper_portfolios p
                          JOIN paper_accounts a ON a.id=p.id WHERE p.id=?""", (book,)).fetchone()
    if found is None:
        raise HTTPException(404, "Portfolio not found.")
    if venues.linked(db, book):
        raise HTTPException(409, "Webull manages the holdings of this portfolio, so a CSV cannot change them.")
    held = {row["symbol"]: dict(shares=row["shares"], basis=row["cost_basis"]) for row in holdings(db, book)}
    # The latest fill per symbol also catches a round trip that left the holding as it was.
    state = [sorted((s, h["shares"], h["basis"]) for s, h in held.items()),
             [tuple(row) for row in db.execute(LAST_FILLS, (book,))]]
    return dict(name=found["name"], profile=found["profile_id"], primary=found["symbol"], cash=found["cash"], held=held,
                version=_version(db, "portfolio", book, state))


def _traded_at(trade):
    return datetime.fromtimestamp(0, UTC) + timedelta(milliseconds=trade["source_time_ms"])


def _latest_mark(db, symbol, now):
    """The latest mark, never older than the last stored trade. This clock can be behind the market's, and the loss
    limit already counts that trade."""
    trade = _last_trade(db, symbol)
    return latest_mark(db, symbol, max(now, _traded_at(trade) + timedelta(milliseconds=1)) if trade else now)[:2]


def _prices(db, symbols, marks=None):
    """The stored prices a valuation rests on: the latest mark (or the one in ``marks``) and the last trade per symbol.
    Indexed reads only."""
    now, found = datetime.now(UTC), {}
    for symbol in symbols:
        trade = _last_trade(db, symbol)
        found[symbol] = (marks[symbol] if marks else _latest_mark(db, symbol, now), trade and tuple(trade))
    return found


def _guards(db, book):
    """({symbol: reason} managed by automation, {symbol: reason} with a working order or ticket)."""
    managed = {row[0]: f"{row[0]} has an open automation position, so automation keeps managing it."
               for row in db.execute(MANAGED, (book,))}
    working = {row[0]: f"{row[0]} has a working order. Cancel it or let it finish first."
               for row in db.execute(ORDERS, (book,))}
    for code, in db.execute(TICKETS, (book,)):
        try:
            symbol = option_chain.contract(code)["underlying"]
        except ValueError:
            symbol = code
        working[symbol] = f"{symbol} has a pending ticket ({code}). Let it finish first."
    return managed, working


def _run_blocker(db, book, mode):
    if mode == "replace" and db.execute("SELECT 1 FROM paper_automation_runs WHERE book=? AND enabled=1 "
                                        "AND paused_at IS NULL", (book,)).fetchone():
        return "Pause automation in this portfolio before replacing its holdings."
    return None


def _same_holding(held, row):
    # Averaged costs carry more digits than an exported file, so equal cents mean an unchanged cost.
    return held["shares"] == row["shares"] and abs(Decimal(held["basis"]) - row["basis"]) < Decimal("0.005")


def _portfolio_plan(db, book, entry):
    """The full change. Reads only. A stored mark values a flow only when it is from the current trading date's sessions
    (exchange calendar, from the overnight open). An older one gives way to the file's price, which parse_csv requires
    on every row; only a holding that is not in the file is removed at a stale mark."""
    now = datetime.now(UTC)
    session_start = _trading_day_bounds(now)[0]
    state = _portfolio(db, book)
    cache = {}

    def marks(symbol):
        if symbol not in cache:
            cache[symbol] = _latest_mark(db, symbol, now)
        return cache[symbol]

    def mark_label(symbol):
        when = marks(symbol)[1]
        if when >= session_start:
            return "session mark"
        return f"stale mark {when.astimezone(EASTERN).date().isoformat()}"

    def held_label(symbol):
        source = details[symbol]["source"]
        return mark_label(symbol) if source == "recorded" else "import" if source == "import" else "basis"

    details = {d["symbol"]: d for d in _position_details(db, book, marks)[1]}
    current = {}
    for symbol, held in state["held"].items():
        shown = details[symbol]
        current[symbol] = dict(shares=held["shares"], basis=held["basis"], price=shown["price"],
                               value=shown["value"] if shown["value"] is not None else held["basis"])
    managed, working = _guards(db, book)
    groups, blockers = _diff(entry["mode"], current, entry["rows"], entry["rejected"], _same_holding, managed, working)
    if blocker := _run_blocker(db, book, entry["mode"]):
        blockers.insert(0, blocker)
    opening = db.execute("SELECT * FROM opening_positions WHERE book=?", (book,)).fetchall()
    anchors, stale = import_anchors(db, book, opening), []
    for key in ("added", "modified", "removed", "unchanged", "rejected"):
        for item in groups[key]:
            symbol, before, after = item["symbol"], item.get("before"), item.get("after")
            if after is not None and "gain" in after:                       # a CSV row, not a held position
                shares, basis = int(after["shares"]), after["basis"]
                mark, when = marks(symbol)
                price = market_price(anchors.get(symbol), mark, when)
                if before and before["shares"] == shares:
                    # A cost-only change moves no shares: nothing to value, and the holding keeps its price and value.
                    item["price_source"] = held_label(symbol)
                    item["after"] = after = {**before, "basis": _text(basis)}
                else:
                    if price is not None and when >= session_start:
                        item["price_source"] = "session mark"
                    else:
                        price, item["price_source"] = (after["value"] / shares).quantize(Decimal("1E-8")), "file price"
                    item["after"] = after = dict(shares=shares, basis=_text(basis), price=_text(price),
                                                 value=_text(price * shares))
            elif key == "removed":
                item["price_source"] = held_label(symbol)
            item.setdefault("before", None)
            item.setdefault("after", None)
            if key in ("added", "modified", "removed"):
                new, old_value = (Decimal(side["value"]) if side else Decimal(0) for side in (after, before))
                item["flow"] = _text(new - old_value)
                if new != old_value and item["price_source"].startswith("stale"):
                    stale.append(f"{symbol} ({item['price_source'].split()[-1]})")
    warnings = []
    if stale:
        warnings.append("Valued at a stored price from an earlier session, because the file has no price for them: "
                        + ", ".join(sorted(stale)[:20]) + (f" and {len(stale) - 20} more" if len(stale) > 20 else "")
                        + ".")
    if entry["cash"]:
        warnings.append(f"The file lists ${entry['cash']:,.2f} in cash. An import changes holdings only, so portfolio "
                        f"cash stays at ${Decimal(state['cash']):,.2f}.")
    if entry["mode"] == "replace" and db.execute("SELECT 1 FROM contracts WHERE book=? AND qty>0", (book,)).fetchone():
        warnings.append("Option contracts are not part of a holdings CSV and stay as they are.")
    if entry["mode"] == "replace" and (kept := [s for s in managed if s in current]):
        warnings.append(f"Automation manages {', '.join(sorted(kept))}, so those holdings stay as they are.")
    changed = [item for key in ("added", "modified", "removed") for item in groups[key]]
    flow = sum((Decimal(item["flow"]) for item in changed), Decimal(0))
    before = sum((Decimal(held["value"]) for held in current.values()), Decimal(0))
    return dict(state=state, groups=groups, blockers=blockers, warnings=warnings, changed=changed, marks=cache,
                totals=dict(value_before=_text(before), value_after=_text(before + flow), net_flow=_text(flow),
                            csv_cash=_text(entry["cash"])))


def _adjustments(db, book, plan):
    """One row per changed holding: (symbol, primary?, new shares, new basis, adjustment columns)."""
    rows = []
    for item in plan["changed"]:
        symbol, before, after = item["symbol"], item["before"], item["after"]
        old_shares, old_basis = (before["shares"], Decimal(before["basis"])) if before else (0, Decimal(0))
        shares, basis = (after["shares"], Decimal(after["basis"])) if after else (0, Decimal(0))
        source = {"file price": "csv", "import": "import", "basis": "basis"}.get(item["price_source"], "mark")
        measured = standing.holding_value(db, book, symbol, old_shares, old_basis)[1] if before else Decimal(0)
        if shares == old_shares:
            # A cost-only change: the loss limit keeps its own value, which can differ from the displayed one.
            price, measured = measured / shares, Decimal(0)
        else:
            # A removed holding has no unit price of its own.
            price = Decimal(after["price"]) if after else Decimal(before["value"]) / old_shares
            measured = price * shares - measured
        rows.append((symbol, shares, _text(basis), (shares - old_shares, _text(price), item["flow"],
                                                    _text(basis - old_basis), source, _text(measured))))
    return rows


def _write_portfolio(db, book, entry, plan, rows, confirm):
    state = _portfolio(db, book)
    if state["version"] != entry["version"]:
        raise HTTPException(409, STALE.format("portfolio"))
    _confirm(entry["mode"], confirm, state["name"])
    managed, working = _guards(db, book)
    protected = {**working, **managed}
    if named := [protected[row[0]] for row in rows if row[0] in protected]:
        raise HTTPException(409, " ".join(named))
    if blocker := _run_blocker(db, book, entry["mode"]):
        raise HTTPException(409, blocker)
    if _prices(db, plan["prices"]) != plan["prices"]:
        raise PricesMoved()
    # This portfolio's own newest order: SQLite reuses the ids of a deleted portfolio's orders. By id, not by time,
    # because the clock can step back.
    [last_order] = db.execute(NEWEST_ORDER, (book,)).fetchone()
    batch, applied = _record(db, "portfolio", book, entry, plan, state["profile"])
    for symbol, shares, basis, adjustment in rows:
        if symbol == state["primary"]:
            db.execute("UPDATE paper_accounts SET shares=?,cost_basis=? WHERE id=?", (shares, basis, book))
        else:
            db.execute("INSERT OR REPLACE INTO paper_positions VALUES (?,?,?,?)", (book, symbol, shares, basis))
        db.execute("""INSERT INTO portfolio_adjustments
            (book,batch,symbol,quantity,price,value,basis,source,equity_value,last_order,applied_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (book, batch, symbol, *adjustment, last_order, applied))
    return batch, applied


# ---------------------------------------------------------------------------- watchlists

def _watchlist(db, key):
    found = db.execute("SELECT * FROM watchlists WHERE id=?", (key,)).fetchone()
    if found is None or found["owner"] is None:
        raise HTTPException(404, "Unknown watchlist.")
    return dict(name=found["name"], profile=found["owner"], items=json.loads(found["items"] or "[]"),
                version=_version(db, "watchlist", key, found["items"]))


def _number(value):
    return None if value is None else Decimal(str(value))


def _watchlist_plan(db, key, entry):
    state = _watchlist(db, key)
    current = {item["symbol"]: item for item in state["items"]}

    def same(held, row):
        if entry["mode"] == "update" and all(row[name] is None for name in NUMBERS):
            return True          # a symbols-only row says nothing about the saved figures
        return all(_number(held.get(name)) == row[name] for name in NUMBERS)

    groups, blockers = _diff(entry["mode"], current, entry["rows"], entry["rejected"], same)
    for items in groups.values():
        for item in items:
            item.setdefault("before", None)
            item["after"] = item.get("after") and {name: _text(value) if isinstance(value, Decimal) else value
                                                   for name, value in item["after"].items()}
    updated = {item["symbol"]: item["after"] for key in ("unchanged", "modified", "added") for item in groups[key]}
    if entry["mode"] == "replace":
        saved = [updated[row["symbol"]] for row in entry["rows"]]
    else:
        saved = [updated.get(symbol, item) for symbol, item in current.items()] + [
            item["after"] for item in groups["added"]]
    if len(saved) > MAX_LIST:
        blockers.insert(0, f"A watchlist holds at most {MAX_LIST} symbols.")
    warnings = ["Cash rows are not part of a watchlist and were skipped."] if entry["cash"] else []
    return dict(state=state, groups=groups, blockers=blockers, warnings=warnings, items=saved,
                totals=dict(symbols_before=len(current), symbols_after=len(saved)))


def _write_watchlist(db, key, entry, plan, confirm):
    state = _watchlist(db, key)
    if state["version"] != entry["version"]:
        raise HTTPException(409, STALE.format("watchlist"))
    _confirm(entry["mode"], confirm, state["name"])
    db.execute("UPDATE watchlists SET items=? WHERE id=?", (json.dumps(plan["items"]), key))
    return _record(db, "watchlist", key, entry, plan, state["profile"])


# ---------------------------------------------------------------------------- shared flow

def _confirm(mode, confirm, name):
    if mode == "replace" and confirm != name:
        raise HTTPException(422, f"Type the name “{name}” to confirm the replacement.")


def flow_time(db, book):
    """When an import or a deposit happens: now, but always after this portfolio's latest fill, import and standing-day
    baseline. Readers order those events by time, so an equal microsecond or a clock that stepped back would put it on
    the wrong side of one."""
    moment = datetime.now(UTC)
    for sql in LATEST_EVENTS:
        if (latest := db.execute(sql, (book,)).fetchone()) and latest[0]:
            moment = max(moment, datetime.fromisoformat(latest[0]) + timedelta(microseconds=1))
    return moment


def _record(db, kind, target, entry, plan, profile):
    # Stamped inside the transaction, so it follows every committed event.
    moment = flow_time(db, target) if kind == "portfolio" else datetime.now(UTC)
    for trade in filter(None, (_last_trade(db, symbol) for symbol in plan.get("prices", ()))):
        # The import's price replaces every trade already stored, even one this clock has not reached.
        moment = max(moment, _traded_at(trade) + timedelta(microseconds=1))
    batch, applied = str(uuid4()), stamp(moment)
    counts = [len(plan["groups"][key]) for key in ("added", "modified", "removed", "unchanged", "rejected")]
    targets = (target, None) if kind == "portfolio" else (None, target)
    db.execute("INSERT INTO import_batches VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (batch, *targets, entry["mode"], entry["sha256"], *counts, applied, profile))
    return batch, applied


def _shape(plan):
    """What the preview showed, without its prices: apply must do exactly this or be refused."""
    return {key: [(item["row"], item["symbol"], item.get("reason")) for item in items]
            for key, items in plan["groups"].items()}


def _reading(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    return closing(db)


PLANS = {"portfolio": _portfolio_plan, "watchlist": _watchlist_plan}


def _authorize(request, kind, target):
    path, token = request.app.state.feed.db_path, request.cookies.get(auth.COOKIE_NAME)
    try:
        if kind == "portfolio":
            auth.require_book_write(path, target, token)
        else:
            with _reading(path) as db:
                owner = _watchlist(db, target)["profile"]
            auth.require_profile_write(path, owner, token)
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    return path


def _preview(request, kind, target, body):
    path = _authorize(request, kind, target)
    rejected = []
    try:
        parsed = parse_csv(body.data, kind == "portfolio", rejected)
    except (ValueError, csv.Error) as error:
        raise HTTPException(422, str(error)) from None
    entry = dict(kind=kind, target=target, mode=body.mode, sha256=sha256(body.data.encode()).hexdigest(),
                 rows=parsed["rows"], cash=parsed["cash"], rejected=rejected, expires=monotonic() + PREVIEW_SECONDS)
    with _reading(path) as db:
        plan = PLANS[kind](db, target, entry)
    entry.update(version=plan["state"]["version"], shape=_shape(plan))
    preview_id = uuid4().hex
    with _lock:
        while len(_previews) >= MAX_PREVIEWS:
            _previews.popitem(last=False)
        _previews[preview_id] = entry
    return dict(preview_id=preview_id, mode=body.mode, target_version=entry["version"], rows=plan["groups"],
                totals={**{key: len(items) for key, items in plan["groups"].items()}, **plan["totals"]},
                warnings=plan["warnings"], can_apply=not plan["blockers"], blockers=plan["blockers"],
                expires_in=PREVIEW_SECONDS)


def _apply(request, kind, target, body):
    path = _authorize(request, kind, target)
    for _ in range(APPLY_ATTEMPTS):
        try:
            return _apply_once(path, kind, target, body)
        except PricesMoved:
            continue        # value it again at the newer price
    raise HTTPException(409, MOVED)


def _apply_once(path, kind, target, body):
    with _reading(path) as db:
        (_portfolio if kind == "portfolio" else _watchlist)(db, target)     # 404 or 409 before anything else
        with _lock:
            entry = _previews.get(body.preview_id)
            if entry and entry["expires"] <= monotonic():
                entry = _previews.pop(body.preview_id) and None
        if entry is None or (entry["kind"], entry["target"]) != (kind, target):
            raise HTTPException(409, GONE)
        plan = PLANS[kind](db, target, entry)
        if plan["state"]["version"] != entry["version"]:
            raise HTTPException(409, STALE.format(kind))
        _confirm(entry["mode"], body.confirm, plan["state"]["name"])
        if plan["blockers"]:
            raise HTTPException(409, " ".join(plan["blockers"]))
        if _shape(plan) != entry["shape"]:
            named = [item["reason"] for item in plan["groups"]["rejected"]
                     if (item["row"], item["symbol"], item["reason"]) not in entry["shape"]["rejected"]]
            raise HTTPException(409, " ".join([*named, "Preview the file again."]))
        rows = None
        if kind == "portfolio":
            plan["prices"] = _prices(db, [item["symbol"] for item in plan["changed"]], plan["marks"])
            rows = _adjustments(db, target, plan)
    with transaction(path) as db:
        batch, applied = (_write_portfolio(db, target, entry, plan, rows, body.confirm) if kind == "portfolio"
                          else _write_watchlist(db, target, entry, plan, body.confirm))
    with _lock:
        _previews.pop(body.preview_id, None)
    return dict(batch_id=batch, mode=entry["mode"], applied_at=applied,
                totals={**{key: len(items) for key, items in plan["groups"].items()}, **plan["totals"]})


@router.post("/api/portfolios/{book}/import/preview")
def preview_portfolio(book: UUID | Literal["live"], body: Preview, request: Request):
    return _preview(request, "portfolio", str(book), body)


@router.post("/api/portfolios/{book}/import/apply")
def apply_portfolio(book: UUID | Literal["live"], body: Apply, request: Request):
    return _apply(request, "portfolio", str(book), body)


@router.post("/api/watchlists/{watchlist_id}/import/preview")
def preview_watchlist(watchlist_id: UUID, body: Preview, request: Request):
    return _preview(request, "watchlist", str(watchlist_id), body)


@router.post("/api/watchlists/{watchlist_id}/import/apply")
def apply_watchlist(watchlist_id: UUID, body: Apply, request: Request):
    return _apply(request, "watchlist", str(watchlist_id), body)
