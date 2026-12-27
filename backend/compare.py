"""Compare stocks and paper portfolios with the market indexes (Prompt 89). Read-only display data: no order, no model.

    GET /api/compare?symbols=AAPL,SPY&range=3M
    GET /api/compare/portfolio?book=<id>|all&profile=<id>&range=3M&benchmarks=SPY,QQQ
    GET /api/live/compare?account=<id>|all&range=3M&benchmarks=SPY,QQQ        (live_routes.py)

Every line is the percent change of regular-session closing prices since one shared starting close. The indexes are
measured by the funds that follow them (SPY, QQQ, DIA, IWM), as prices without dividends. Prices come from
``history.get_history``, which keeps them in SQLite and asks Schwab only for what is missing.

A portfolio's line is its time-weighted return. The book's own records are replayed in order: starting cash, deposits,
CSV imports, stock fills and local option fills. Money or shares that arrive or leave from outside split the return at
that moment, so they are never a gain or a loss. Everything held is valued at that moment too: on a straight line
between the prices known around it that day (the open, the close and the book's own fills). The indexes start at the same
close as the portfolio, so both cover the same days.

A book linked to a Webull paper account keeps its orders at Webull. It uses the daily values that automation recorded.

Holdings that arrived from outside (Prompt 92) have an average price, but nobody knows when they were bought. So a book
that began with an import counts those shares over the whole range, as if they had been held all along, and a LIVE account
does that with everything it holds now. ``assumed`` says until when. The real gain since the purchase comes from the
average prices and stands beside the line."""
from bisect import bisect_right
import asyncio
from calendar import monthrange
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import math
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request

from . import auth, history, holdings, schwab
from .timeframes import EASTERN, session_bounds

router = APIRouter(prefix="/api/compare")
INDEXES = {"SPY": "S&P 500", "QQQ": "Nasdaq-100", "DIA": "Dow 30", "IWM": "Russell 2000"}
REFERENCE = "SPY"
INTRADAY = {"1D": ("5m", 1), "5D": ("15m", 5)}      # bar interval, sessions shown
MONTHS = {"1M": 1, "3M": 3, "6M": 6, "1Y": 12}
Range = Literal["1D", "5D", "1M", "3M", "6M", "YTD", "1Y"]
TICKER = re.compile(r"[A-Z][A-Z0-9.\-]{0,11}")
MAX_SYMBOLS, MAX_BOOKS, MAX_HELD, MAX_EVENTS = 6, 50, 100, 20_000
OLD = 5 * 86_400_000                # a price older than this at a point makes the point an estimate
PARALLEL = 4                        # Schwab requests at a time
BUDGET = 45                         # requests per minute that stay free for the trading feed
_client = None                      # tests: a stand-in for the shared Schwab client
_cache, _lock = {}, Lock()


# ---------------------------------------------------------------------------- prices

def _day(ms):
    return _eastern(ms).date()


def _eastern(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).astimezone(EASTERN)


def _midnight(day):
    return int(datetime.combine(day, datetime.min.time(), EASTERN).timestamp() * 1000)


def _session(day):
    """(open, close) of the regular session of a day, or None."""
    bounds = session_bounds(day)
    return tuple(int(moment.timestamp() * 1000) for moment in bounds) if bounds else None


def _start(key, now):
    """First calendar day of a daily range. The change is measured from the last close before it."""
    today = _day(now)
    if key == "YTD":
        return date(today.year, 1, 1)
    year, month = divmod(today.year * 12 + today.month - 1 - MONTHS[key], 12)
    return date(year, month + 1, min(today.day, monthrange(year, month + 1)[1]))


class Closes:
    """One symbol's closing prices with the moment each became known, oldest first. ``opens`` holds (time, price)."""

    def __init__(self, bars=(), message="", loading=False, asked=0):
        self.ends, self.prices, self.message, self.loading, self.asked = [], [], message, loading, asked
        self.opens = []
        for bar in bars:
            start = bar["ts_ms"]
            if bar["interval"] == "1d":
                start, end = _session(_day(start)) or (None, None)
            else:
                end = start + history.INTERVAL_MS[bar["interval"]]
            if end and math.isfinite(bar["close"]) and bar["close"] > 0:
                self.ends.append(end)
                self.prices.append(bar["close"])
                if math.isfinite(bar["open"]) and bar["open"] > 0:
                    self.opens.append((start, bar["open"]))

    def at(self, ms):
        """(time, price) of the last close known at this moment, or None."""
        index = bisect_right(self.ends, ms) - 1
        return (self.ends[index], self.prices[index]) if index >= 0 else None


def _cached(key, value=None, seconds=0):
    with _lock:
        now = monotonic()
        if value is None:
            expires, found = _cache.get(key, (0, None))
            return found if expires > now else None
        for old in [name for name, (expires, _) in _cache.items() if expires <= now]:
            del _cache[old]
        if len(_cache) >= 512:
            _cache.clear()
        _cache[key] = (now + seconds, value)
        return value


def _busy(client):
    limiter = getattr(client, "limiter", None)
    return limiter is not None and limiter.remaining - limiter.kept < BUDGET


async def _closes(db, symbol, key, now):
    interval = INTRADAY[key][0] if key in INTRADAY else "1d"
    # One span for all daily ranges, so switching between them asks Schwab only once.
    start = _midnight(_day(now) - timedelta(days=12) if key in INTRADAY else _start("1Y", now) - timedelta(days=12))
    name = (str(db), symbol, interval, start)
    if found := _cached(name):
        return found
    loading = False
    try:
        client = _client or schwab.get_client()
        if loading := _busy(client):
            bars, message = await asyncio.to_thread(history.read_bars, db, symbol, interval, start, now, "schwab"), ""
        else:
            found = await history.get_history(symbol, interval, start, now, db_path=db, now=now, schwab_client=_client)
            bars, message = found["bars"], found["message"] if found["status"] != "ok" else ""
    except Exception as error:      # a price problem never takes the page down
        bars, message = [], f"Prices could not be read ({type(error).__name__})."
    closes = await asyncio.to_thread(Closes, bars, message.removeprefix("schwab: "), loading, now)
    # An index moves with every bar. A held stock may be up to five minutes behind during the day.
    seconds = 20 if loading or message else 600 if interval == "1d" else 60 if symbol in INDEXES else 300
    return _cached(name, closes, seconds)


async def _load(db, symbols, key, now):
    gate = asyncio.Semaphore(PARALLEL)

    async def one(symbol):
        async with gate:
            return await _closes(db, symbol, key, now)
    return dict(zip(symbols, await asyncio.gather(*(one(symbol) for symbol in symbols))))


def _points(closes, key, now):
    """The moments of the range on one symbol's timeline: the starting close, then every close shown."""
    if not closes.ends:
        return []
    if key in INTRADAY:
        days = sorted({_day(end - 1) for end in closes.ends})[-INTRADAY[key][1]:]
        start = _midnight(days[0])
    else:
        start = _midnight(_start(key, now))
    return closes.ends[max(0, bisect_right(closes.ends, start) - 1):]


def _drawdown(growth):
    peak, worst = 0.0, 0.0
    for value in growth:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1 if peak > 0 else -1)
    return round(worst * 100, 4)


def _percent(ratio):
    return round((ratio - 1) * 100, 4)


def _line(symbol, closes, first, last):
    """A symbol's percent change between two moments, starting at its close at the first one."""
    line = dict(key=symbol, name=INDEXES.get(symbol), points=[], change=None, versus=None, since=None, through=None,
                drawdown=None, message=closes.message)
    begin = bisect_right(closes.ends, first) - 1
    shown = range(max(begin, 0), bisect_right(closes.ends, last))
    if len(shown) < 2:
        line["message"] = line["message"] or "No prices for this range."
        return line
    base = closes.prices[shown[0]]
    ratios = [closes.prices[index] / base for index in shown]
    line.update(points=[[max(closes.ends[index], first), _percent(ratio)] for index, ratio in zip(shown, ratios)],
                change=_percent(ratios[-1]), drawdown=_drawdown(ratios), through=closes.ends[shown[-1]],
                since=closes.ends[0] if begin < 0 else None)      # it has no price at the start of the range
    return line


def _versus(line, closes, reference):
    """Percentage points ahead of the reference over exactly the days that both lines cover."""
    if not line["points"]:
        return None
    first, last = line["points"][0][0], line["points"][-1][0]
    start, end = reference.at(first), reference.at(last)
    ours, theirs = closes.at(first), closes.at(last)
    if not (start and end and ours and theirs) or start[0] == end[0]:
        return None
    return round((theirs[1] / ours[1] - end[1] / start[1]) * 100, 4)


def _settled(key, through):
    return "" if key in INTRADAY or not through else f"Closing prices through {_day(through):%b} {_day(through).day}."


async def compare_symbols(db, symbols, key, now=None):
    now = now or history.now_ms()
    closes = await _load(db, list(dict.fromkeys([REFERENCE, *symbols])), key, now)
    clock = closes[REFERENCE] if closes[REFERENCE].ends else max(closes.values(), key=lambda one: one.ends[-1:])
    points = _points(clock, key, now)
    lines = []
    for symbol in symbols:
        line = _line(symbol, closes[symbol], points[0], points[-1]) if points else _line(symbol, closes[symbol], 0, 0)
        if symbol != REFERENCE:
            line["versus"] = _versus(line, closes[symbol], closes[REFERENCE])
        lines.append(line)
    notes = [_settled(key, points[-1])] if points else []
    if any(one.loading for one in closes.values()):
        notes.append("Some prices are still loading. Refresh in a minute.")
    return dict(range=key, interval=INTRADAY[key][0] if key in INTRADAY else "1d", start=points[0] if points else None,
                through=points[-1] if points else None, lines=lines, notes=[note for note in notes if note])


# ---------------------------------------------------------------------------- portfolios

class Unavailable(Exception):
    """This portfolio has nothing to compare. The message says why."""


def _ms(text):
    moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return int((moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp() * 1000)


def _number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Not a finite number.")
    return value


def _reader(db):
    connection = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def _books(c, book, profile):
    rows = c.execute("""SELECT p.id, p.name, p.profile_id, p.starting_cash, s.book IS NOT NULL AS webull
                        FROM paper_portfolios p LEFT JOIN sandbox_book s ON s.book=p.id
                        WHERE p.profile_id=? AND (? OR p.id=?) ORDER BY p.rowid LIMIT ?""",
                     (profile, book == "all", book, MAX_BOOKS + 1)).fetchall()
    if not rows:
        raise LookupError("Portfolio not found.")
    return rows


@dataclass
class Records:
    """What the selected accounts did. ``days`` replaces the events of an account whose orders are kept elsewhere."""
    events: list = field(default_factory=list)
    marks: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    held: tuple = ()                # what they hold now
    assumed: int | None = None      # until this moment, holdings from outside count as if held all along
    days: list | None = None


# An event is (time, order, kind, holding, quantity, price). At the same moment money and imports come before trades.
def _events(c, row, ends):
    """(everything that ever changed one local book, oldest first, or None for a book that was never used; the moment of
    the import it began with, when that lies inside the range)."""
    book, events, flows = row["id"], [], []
    imported = c.execute("SELECT symbol, shares, value, imported FROM opening_positions WHERE book=?", (book,)).fetchall()
    for item in imported:
        if item["shares"]:
            events.append((_ms(item["imported"]), 0, "opening", (book, item["symbol"], 1), item["shares"],
                           _number(item["value"]) / item["shares"]))
    for item in c.execute("""SELECT symbol, quantity, price, source, applied_at FROM portfolio_adjustments
                             WHERE book=? AND quantity<>0 ORDER BY id""", (book,)):
        events.append((_ms(item["applied_at"]), 0, "marked" if item["source"] == "mark" else "import",
                       (book, item["symbol"], 1), item["quantity"], _number(item["price"])))
    # +status: read by account. The small account index is enough, and the status of old orders is not selective.
    fills = c.execute("""SELECT o.symbol, o.side, o.quantity, f.price, f.executed_at FROM paper_orders o
                         JOIN paper_fills f ON f.order_id=o.id WHERE o.account_id=? AND +o.status='filled'
                         ORDER BY o.id LIMIT ?""", (book, MAX_EVENTS + 1)).fetchall()
    tickets = c.execute("""SELECT code, side, qty, price, submitted FROM tickets WHERE book=? AND status='filled'
                           ORDER BY submitted LIMIT ?""", (book, MAX_EVENTS + 1)).fetchall()
    if len(fills) + len(tickets) > MAX_EVENTS:
        raise Unavailable("This portfolio has more trades than the comparison can replay.")
    for item in fills:
        events.append((_ms(item["executed_at"]), 1, "trade", (book, item["symbol"], 1),
                       item["quantity"] * (1 if item["side"] == "buy" else -1), _number(item["price"])))
    for item in tickets:
        events.append((_ms(item["submitted"]), 1, "trade", (book, item["code"], 100),
                       item["qty"] * (1 if item["side"] == "BUY" else -1), _number(item["price"])))
    if not events:
        return None, None
    used, began = min(event[0] for event in events), None
    first = [event for event in events if event[0] == used]
    if used > ends[0] and all(event[2] != "trade" and event[4] > 0 for event in first):
        # The shares were owned before they were imported.
        events = [(ends[0], 0, "opening", *event[3:]) if event[0] == used else event for event in events]
        used, began = ends[0], used
    # An unused cash book has no return. Its cash counts from the last close before the first trade, so the whole first
    # day is measured. An imported book did not exist at that close, so it starts at the first one after the import.
    if not imported and began is None:
        used = next((end for end in reversed(ends) if end <= used), used)
    flows.append((used, 0, "cash", None, 0, _number(row["starting_cash"])))
    for item in c.execute("SELECT amount, added_at FROM portfolio_contributions WHERE portfolio_id=?", (book,)):
        flows.append((max(used, _ms(item["added_at"])), 0, "cash", None, 0, _number(item["amount"])))
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='distributions'").fetchone():
        for item in c.execute(
            "SELECT total_amount, credited_at FROM distributions WHERE book=? AND credited_at IS NOT NULL", (book,),
        ):
            flows.append((max(used, _ms(item["credited_at"])), 0, "income", None, 0, _number(item["total_amount"])))
    return sorted(flows + events, key=lambda event: event[:2]), began


def _complete(c, book, events):
    """Whether the replayed records end at the cash and shares that the book really has."""
    cash, held = 0.0, {}
    for _, _, kind, holding, quantity, price in events:
        if kind in ("cash", "income"):
            cash += price
            continue
        held[holding[1]] = held.get(holding[1], 0) + quantity
        if kind == "trade":
            cash -= quantity * price * holding[2]
    account = c.execute("SELECT symbol, cash, shares FROM paper_accounts WHERE id=?", (book,)).fetchone()
    actual = {row["symbol"]: row["shares"] for row in c.execute(
        """SELECT symbol, shares FROM paper_positions WHERE account_id=?
           UNION ALL SELECT code, qty FROM contracts WHERE book=?""", (book, book))}
    actual[account["symbol"]] = account["shares"]
    return (abs(cash - _number(account["cash"])) < .02 + abs(cash) * 1e-9
            and {k: v for k, v in held.items() if v} == {k: v for k, v in actual.items() if v})


def _marks(c, events):
    """Recorded prices of the option contracts, as closes: (the latest bid of a day, when it was seen)."""
    found = {}
    for code in {event[3][1] for event in events if event[3] and event[3][2] == 100}:
        marks = found[code] = Closes()
        for row in c.execute("SELECT seen, mark FROM option_marks WHERE code=? ORDER BY seen", (code,)):
            marks.ends.append(_ms(row["seen"]))
            marks.prices.append(_number(row["mark"]))
    return found


def _held(events, first):
    """Stock symbols that need prices: held at the first moment or traded after it."""
    before, needed = {}, set()
    for at, _, _, holding, quantity, _ in events:
        if holding and holding[2] == 1:
            if at > first:
                needed.add(holding[1])
            else:
                before[holding] = before.get(holding, 0) + quantity
    return needed | {holding[1] for holding, quantity in before.items() if quantity}


class Known:
    """Every price known of the holdings, to value them between two closes: opens, closes, option bids and own fills."""

    def __init__(self, events, prices):
        self.events, self.prices, self.lines = events, prices, None

    def _line(self, holding):
        if self.lines is None:
            self.lines, self.fills = {}, {}
            for at, _, kind, traded, _, price in self.events:
                if kind in ("trade", "marked"):
                    self.fills.setdefault(traded[1], []).append((at, price, kind == "marked"))
        code = holding[1]
        if code not in self.lines:
            closes = self.prices.get(code)
            # Without any recorded price the last fill or the price in the file stands in, as at every close.
            points = [*((at, price, True) for at, price in (*closes.opens, *zip(closes.ends, closes.prices))),
                      *self.fills.get(code, ())] if closes and closes.ends else []
            points.sort(key=lambda point: point[0])
            self.lines[code] = [point[0] for point in points], points
        return self.lines[code]

    def at(self, holding, ms):
        """(time, price, whether it rests on a recorded price and not only on a fill) of a holding at any moment, or None.
        In a session only the prices of that session count, if it has any, because a stock can open far from its last
        close. At night it is the last price before."""
        times, points = self._line(holding)
        if not times:
            return None
        index = bisect_right(times, ms)
        before, after = index - 1 if index else None, index if index < len(times) else None
        session = _session(_day(ms))
        if session and session[0] <= ms < session[1]:
            late = after is not None and times[after] <= session[1]
            early = before is not None and times[before] >= session[0]
            if early and late:
                (start, low, sure), (end, high, known) = points[before], points[after]
                return ms, low + (high - low) * (ms - start) / (end - start), sure or known
            if late:
                return ms, *points[after][1:]
        return points[before] if before is not None else (ms, *points[after][1:])


def replay(events, ends, prices):
    """([(moment, growth, estimated)], holdings that had no closing price) at the given moments, from the first one at
    which there is any value.

    Growth is time-weighted: it is settled at every close and just before every flow, never across one."""
    cash, held, newest, out, unpriced = 0.0, {}, {}, [], set()
    growth, previous, index, known = 1.0, None, 0, Known(events, prices)

    def value():
        return cash + sum(quantity * holding[2] * newest[holding][1] for holding, quantity in held.items() if quantity)

    def settle():
        nonlocal growth, previous
        if previous is None:
            return
        now = max(value(), 0.0)
        if previous > 0:
            growth *= now / previous
        previous = now

    for end in ends:
        while index < len(events) and events[index][0] <= end:
            at, _, kind, holding, quantity, price = events[index]
            index += 1
            if kind == "income":        # credited distributions add cash as internal investment return
                cash += price
                continue
            if kind == "trade":         # at its own price a trade moves value between cash and shares and changes neither
                newest[holding] = (at, price, False)
                cash -= quantity * price * holding[2]
            else:
                if previous is not None:
                    for other, count in held.items():
                        if count and (found := known.at(other, at)):
                            newest[other] = found
                if kind == "marked":
                    newest[holding] = (at, price, True)
                elif holding and not held.get(holding):
                    # Imported shares arrive at the price of that moment. The one in the file can be old.
                    newest[holding] = known.at(holding, at) or (at, price, False)
                settle()
                if kind == "cash":
                    cash += price
            if holding:
                held[holding] = held.get(holding, 0) + quantity
            if kind != "trade" and previous is not None:
                previous = max(value(), 0.0)
        estimated = False
        for holding, quantity in held.items():
            if quantity:
                close = prices.get(holding[1])
                found = close.at(end) if close else None
                if found and found[0] >= newest[holding][0]:
                    newest[holding] = (*found, True)
                at, _, recorded = newest[holding]
                estimated |= not recorded or end - at > OLD
                if not recorded:
                    unpriced.add(holding[1])
        if previous is None:
            previous = value()
            if previous <= 0:
                previous = None
                continue
        else:
            settle()
        out.append((end, growth, estimated))
    return out, unpriced


def _names(names):
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _read_books(db, book, profile, ends):
    """One consistent read of the selected paper books."""
    with closing(_reader(db)) as c:
        c.execute("BEGIN")
        rows = _books(c, book, profile)
        if book != "all" and rows[0]["webull"]:
            return Records(days=_webull_days(c, book), held=holdings.paper(c, book).holdings)
        notes, events, held, began = [], [], [], []
        if len(rows) > MAX_BOOKS:
            notes.append(f"Only the first {MAX_BOOKS} portfolios are included.")
        local = [row for row in rows[:MAX_BOOKS] if not row["webull"]]
        if linked := [row["name"] for row in rows if row["webull"]]:
            notes.append(f"Without {_names(linked)}: Webull paper accounts are compared on their own.")
        unused, broken = [], []
        for row in local:
            try:
                found, since = _events(c, row, ends)
            except (TypeError, ValueError, ZeroDivisionError):
                broken.append(row["name"])
                continue
            if found is None:
                unused.append(row["name"])
                continue
            if not _complete(c, row["id"], found):
                broken.append(row["name"])
            events += found
            began.append(since)
            held.append(holdings.paper(c, row["id"]))
        if not events and broken:
            raise Unavailable("The records of this portfolio could not be read.")
        if not events:
            raise Unavailable("This portfolio has no trades or imported holdings yet." if book != "all"
                              else "Your local paper portfolios have no trades or imported holdings yet.")
        if unused and book == "all":
            notes.append(f"Without {_names(unused)}: no trades or imported holdings yet.")
        if broken:
            notes.append(f"Some records of {_names(broken)} are missing, so this return is not exact.")
        events.sort(key=lambda event: event[:2])
        assumed = max(filter(None, began), default=None)
        if assumed:
            day = _eastern(assumed)
            notes.append(f"Before {day:%b} {day.day}, imported shares count as if you had held them all along: the file has their "
                         "average prices, but not when they were bought.")
        return Records(events, _marks(c, events), notes, holdings.together(held), assumed)


def _live_records(accounts, ends):
    """The present holdings of LIVE accounts, held over the whole range. What was traded before is not known here."""
    notes = [one.note for one in accounts if one.note]
    known = [one for one in accounts if one.readable]
    if not known:
        raise Unavailable(notes[0] if notes else "No LIVE account to compare yet.")
    held = holdings.together(known)
    events = [(ends[0], 0, "opening", ("live", item.symbol, 1), item.quantity,
               (item.value or item.cost or 0) / item.quantity) for item in held if item.kind == "stock"]
    if not events:
        raise Unavailable("This account holds no stocks or funds to compare.")
    if cash := sum(one.cash or 0 for one in known):
        events.insert(0, (ends[0], 0, "cash", None, 0, cash))
    if any(one.cash is None for one in known):
        notes.append("Cash is not known for every account and is left out there.")
    if options := [item.symbol for item in held if item.kind != "stock"]:
        notes.append(f"Without {len(options)} option {'position' if len(options) == 1 else 'positions'}: there is no price history for them. What was paid or received for them is part "
                     "of the cash, so the line is less exact.")
    notes.append("The line shows what you hold today as if you had held it the whole time. Earlier trades, deposits and "
                 "withdrawals at the broker are not known here.")
    return Records(events, {}, notes, held, ends[-1])


def _webull_days(c, book):
    """[(session close, value)] that automation recorded for a book linked to Webull."""
    days = []
    for row in c.execute("SELECT session, equity FROM standing_portfolio_days WHERE book=? ORDER BY session", (book,)):
        bounds = session_bounds(date.fromisoformat(row["session"]))
        if bounds and _number(row["equity"]) > 0:
            days.append((int(bounds[1].timestamp() * 1000), _number(row["equity"])))
    return days


async def _growth(db, records, key, closes, now):
    """(points as replay() returns them, the closing prices of the stocks held) of the selected accounts. Adds to the notes."""
    ends, notes = _points(closes[REFERENCE], key, now), records.notes
    owned = {item.symbol for item in records.held if item.kind == "stock"}
    needed = sorted(symbol for symbol in owned | (_held(records.events, ends[0]) if records.days is None else set())
                    if TICKER.fullmatch(symbol))
    if len(needed) > MAX_HELD:
        raise Unavailable(f"The comparison covers up to {MAX_HELD} stocks. This one has {len(needed)}.")
    if records.days is not None:
        if key in INTRADAY:
            raise Unavailable("Webull paper accounts have one value per day. Choose 1M or longer.")
        shown = [day for day in records.days if ends[0] <= day[0] <= ends[-1]]
        if len(shown) < 2:
            raise Unavailable("Not enough daily values yet. They are recorded while automation runs on this account.")
        notes.append("Uses the last value of each day that automation recorded on this Webull paper account. It can be from "
                     "before the close.")
        return [(end, value / shown[0][1], False) for end, value in shown], await _load(db, needed, key, now)
    stocks = await _load(db, needed, key, now)
    if any(one.loading for one in stocks.values()):
        notes.append("Some prices are still loading. Refresh in a minute.")
    if old := {symbol: one.message for symbol, one in stocks.items() if one.message and one.ends}:
        notes.append(f"Prices of {_names(list(old))} may be old. {next(iter(old.values()))}")
    # Held stocks are asked for less often than the indexes. The line ends where all of them were known.
    ends = [end for end in ends if all(end <= one.asked for one in stocks.values())]
    points, unpriced = await asyncio.to_thread(replay, records.events, ends, {**stocks, **records.marks})
    if empty := sorted(unpriced & stocks.keys()):
        notes.append(f"No closing prices for {_names(empty)}: the last known price or cost stands in.")
    if records.marks:
        notes.append("Options count at their last recorded bid.")
    return points, stocks


def holding_rows(held, stocks):
    """[{symbol, kind, quantity, average, price, value, gain}] of the present holdings, the largest first. ``gain`` is the
    percent since the purchase, from the average price."""
    rows = []
    for item in held:
        units = 100 if item.kind == "option" else 1
        latest = stocks[item.symbol].prices[-1:] if item.kind == "stock" and item.symbol in stocks else None
        value = item.quantity * latest[0] if latest else item.value
        rows.append(dict(symbol=item.symbol, kind=item.kind, quantity=item.quantity, value=value, cost=item.cost,
                         price=None if value is None else value / item.quantity / units,
                         average=None if item.cost is None else item.cost / item.quantity / units,
                         gain=None if value is None or not item.cost else _percent(1 + (value - item.cost) / abs(item.cost))))
    return sorted(rows, key=lambda row: -abs(row["value"] or 0))


def total_gain(rows):
    """What the present holdings gained since their purchase, or None without any average price."""
    known = [row for row in rows if row["gain"] is not None]
    paid = sum(abs(row["cost"]) for row in known)
    if not paid:
        return None
    amount = sum(row["value"] - row["cost"] for row in known)
    return dict(percent=_percent(1 + amount / paid), amount=round(amount, 2), cost=round(paid, 2), counted=len(known),
                holdings=len(rows))


def _cost_level(events, rows, growth):
    """Where the line would stand if everything were worth what was paid for it, in the line's own percent. Only for
    holdings that did not change over the range, and only when every price and average is known."""
    if any(event[2] == "trade" or event[0] != events[0][0] for event in events):
        return None
    stocks = [row for row in rows if row["kind"] == "stock"]
    if not stocks or any(row["value"] is None or row["cost"] is None for row in stocks) or growth <= 0:
        return None
    cash = sum(event[5] for event in events if event[2] == "cash")
    began = (sum(row["value"] for row in stocks) + cash) / growth
    return _percent((sum(row["cost"] for row in stocks) + cash) / began) if began > 0 else None


async def _compare(db, key, benchmarks, now, read):
    """``read(ends)`` returns the Records of the accounts to compare."""
    now = now or history.now_ms()
    benchmarks = list(dict.fromkeys(benchmarks))
    result = dict(range=key, interval=INTRADAY[key][0] if key in INTRADAY else "1d", start=None, through=None, lines=[],
                  notes=[], message="", estimated=0, assumed=None, gain=None, cost_level=None, holdings=[])
    closes = await _load(db, list(dict.fromkeys([REFERENCE, *benchmarks])), key, now)
    records = None
    try:
        ends = _points(closes[REFERENCE], key, now)
        if not ends:
            raise Unavailable(closes[REFERENCE].message or "No S&P 500 prices for this range yet.")
        records = await read(ends)
        points, stocks = await _growth(db, records, key, closes, now)
        if len(points) < 2:
            raise Unavailable("No closing price since this portfolio's first trade or import yet.")
    except Unavailable as reason:
        return {**result, "message": str(reason)}
    first, last = points[0][0], points[-1][0]
    growth = [point[1] for point in points]
    line = dict(key="portfolio", name=None, points=[[end, _percent(value)] for end, value, _ in points],
                change=_percent(growth[-1]), versus=None, since=None, through=last, drawdown=_drawdown(growth), message="")
    lines = [line]
    for symbol in benchmarks:
        index = _line(symbol, closes[symbol], first, last)
        if index["change"] is not None and index["since"] is None and index["through"] == last:
            index["versus"] = round(line["change"] - index["change"], 4)        # the portfolio's lead over this index
        lines.append(index)
    rows = holding_rows(records.held, stocks)
    for row in rows:
        row.update(change=None, versus=None, since=None)
        if row["kind"] == "stock" and row["symbol"] in stocks:
            own = _line(row["symbol"], stocks[row["symbol"]], first, last)
            row.update(change=own["change"], since=own["since"], versus=_versus(own, stocks[row["symbol"]], closes[REFERENCE]))
    notes = records.notes
    if first > ends[0]:
        since = _eastern(first)
        notes.insert(0, f"Since {since:%b} {since.day}, the first close to compare from.")
    return {**result, "start": first, "through": last, "lines": lines,
            "notes": [note for note in dict.fromkeys([_settled(key, last), *notes]) if note],
            "estimated": sum(estimated for *_, estimated in points), "gain": total_gain(rows), "holdings": rows,
            "cost_level": _cost_level(records.events, rows, growth[-1]) if records.events else None,
            "assumed": min(records.assumed, last) if records.assumed and records.assumed > first else None}


async def compare_portfolio(db, book, profile, key, benchmarks=(REFERENCE,), now=None):
    return await _compare(db, key, benchmarks, now, lambda ends: asyncio.to_thread(_read_books, db, book, profile, ends))


async def compare_live(db, account, profile, key, benchmarks=(REFERENCE,), now=None):
    async def read(ends):
        return _live_records(await holdings.live(db, profile, account), ends)
    return await _compare(db, key, benchmarks, now, read)


# ---------------------------------------------------------------------------- routes

def _local(request):
    from .main import require_local_dashboard
    require_local_dashboard(request)
    return request.app.state.feed.db_path


def _symbols(text):
    symbols = list(dict.fromkeys(part.strip().upper() for part in text.split(",") if part.strip()))
    if not 1 <= len(symbols) <= MAX_SYMBOLS or not all(TICKER.fullmatch(symbol) for symbol in symbols):
        raise HTTPException(422, f"Choose 1 to {MAX_SYMBOLS} stock symbols.")
    return symbols


def indexes(text):
    wanted = _symbols(text)
    if not INDEXES.keys() >= set(wanted):
        raise HTTPException(422, "Choose from " + ", ".join(INDEXES) + ".")
    return wanted


@router.get("")
async def symbols_route(request: Request, symbols: Annotated[str, Query(max_length=100)],
                        span: Annotated[Range, Query(alias="range")] = "3M"):
    return await compare_symbols(_local(request), _symbols(symbols), span)


@router.get("/portfolio")
async def portfolio_route(request: Request, book: UUID | Literal["live", "all"], profile: UUID,
                          span: Annotated[Range, Query(alias="range")] = "3M",
                          benchmarks: Annotated[str, Query(max_length=40)] = REFERENCE):
    db = _local(request)
    wanted = indexes(benchmarks)
    token = request.cookies.get(auth.COOKIE_NAME)
    try:
        if book == "all":
            await asyncio.to_thread(auth.require_profile_write, db, str(profile), token)
        else:
            await asyncio.to_thread(auth.require_book_write, db, str(book), token)
        return await compare_portfolio(db, str(book), str(profile), span, wanted)
    except auth.AuthError as error:
        raise HTTPException(error.status, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
