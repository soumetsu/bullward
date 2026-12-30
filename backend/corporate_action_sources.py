"""Readers for the corporate-action sources (Prompt 101). Downloaded files and API answers are untrusted data.

What each source really publishes (checked against the public files and documentation on 2026-12-30):

* State Street workbook ``spdr-etf-historical-distributions.xlsx``: every listed US SPDR fund (SPY since March 1993)
  with ex, record and payable dates and dividend plus capital gains per share. Amounts are as paid: a fund's amounts are
  not restated when it splits later (XLK, December 2025). It has no declaration date.
* State Street NAV history ``navhist-us-en-<ticker>.xlsx``: daily NAV since December 2003 and shares outstanding since
  2006-05-31, both unadjusted. There is no split column, so a split is read from both series together: overnight the
  NAV divides by the same clean factor that the shares outstanding multiply by. A large jump that is not such a match is
  left as a hole in the coverage instead of a guess. A split smaller than 6 for 5 cannot be told from a market move and
  is not detected.
* Massive ``/stocks/v1/dividends`` and ``/stocks/v1/splits``: as-paid ``cash_amount``, two years on the free plan.
* Webull fund dividends, fund splits and stock dividend calendars. The documentation does not say whether a fund's
  amounts are restated after a split, so they are stored as ``unverified`` and refused across a split. Stock splits have
  no Webull endpoint for US accounts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from io import BytesIO
from math import isfinite, log
import re
import xml.etree.ElementTree as ElementTree
import zipfile

from .timeframes import EASTERN, session_bounds

ISSUER_HOST = "https://www.ssga.com"
ISSUER_DISTRIBUTIONS = "/library-content/products/fund-data/etfs/us/spdr-etf-historical-distributions.xlsx"
ISSUER_NAV = "/library-content/products/fund-data/etfs/us/navhist-us-en-{}.xlsx"
MAX_DOWNLOAD = 8_000_000
MAX_MEMBER = 40_000_000
MAX_ROWS = 60_000
MAX_CASH = 100_000.0
FIRST_DAY = "1980-01-01"

DISTRIBUTION, SPLIT = "distribution", "split"
# Longest normal pause between ex-dates and the longest one still taken as complete history (calendar days). SPY pays
# every 84 to 98 days; its workbook lists later rows for some sector funds with years missing in between.
CADENCE = {"monthly": (50, 75), "quarterly": (105, 130), "semi-annually": (215, 260), "annually": (400, 460)}
SPLIT_FACTORS = tuple(sorted({f for n in (1.5, 2, 3, 4, 5, 6, 8, 10, 15, 20) for f in (float(n), 1 / n)}))


class SourceError(ValueError):
    """A short code for the fetch log. It never contains anything that a provider sent."""


@dataclass(frozen=True)
class Event:
    symbol: str
    kind: str
    ex_date: str
    cash: float | None = None
    currency: str | None = None
    split_from: float | None = None
    split_to: float | None = None
    pay_date: str | None = None
    record_date: str | None = None
    declared_at: str | None = None
    basis: str = "as_paid"
    note: str | None = None


def iso(value, *, required=False) -> str | None:
    """YYYY-MM-DD from an ISO date or timestamp, or None. Anything else is an error, never a guess."""
    if value in (None, "") and not required:
        return None
    text = value[:10] if isinstance(value, str) and (len(value) == 10 or value[10:11] == "T") else ""
    try:
        if date.fromisoformat(text).isoformat() == text and FIRST_DAY <= text < "2100":
            return text
    except ValueError:
        pass
    raise SourceError("bad_date")


def number(value, *, top=1e12) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise SourceError("bad_number")
    try:
        result = float(value.strip() if isinstance(value, str) else value)
    except ValueError:
        raise SourceError("bad_number") from None
    if not isfinite(result) or not 0 <= result <= top:
        raise SourceError("bad_number")
    return result


def shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def combine(events) -> list[Event]:
    """One event per symbol, kind and ex-date. A regular and a special distribution with the same ex-date add up. An
    exact repeat counts once. Whatever stays ambiguous is kept with a note, which load_actions reports as an error."""
    groups: dict[tuple, list[Event]] = {}
    for event in dict.fromkeys(events):
        groups.setdefault((event.symbol, event.kind, event.ex_date), []).append(event)
    result = []
    for (symbol, kind, ex_date), rows in groups.items():
        if len(rows) == 1:
            result.append(rows[0])
            continue
        first, notes = rows[0], [row.note for row in rows if row.note]
        if kind == SPLIT:
            result.append(Event(symbol, kind, ex_date, split_from=first.split_from, split_to=first.split_to,
                                declared_at=first.declared_at, note="Several different splits are listed on this date."))
            continue
        same = {field: {getattr(row, field) for row in rows}
                for field in ("currency", "pay_date", "record_date", "declared_at", "basis")}
        if len(same["currency"]) > 1:
            notes.append("Amounts in several currencies are listed on this date.")
        if len(same["pay_date"]) > 1:
            notes.append("Distributions with different payment dates share this ex-date.")
        only = {field: next(iter(values)) if len(values) == 1 else None for field, values in same.items()}
        result.append(Event(symbol, kind, ex_date, cash=round(sum(row.cash for row in rows), 10),
                            currency=only["currency"] or first.currency, pay_date=only["pay_date"],
                            record_date=only["record_date"], declared_at=only["declared_at"],
                            basis=only["basis"] or "unverified", note=" ".join(dict.fromkeys(notes)) or None))
    return sorted(result, key=lambda event: (event.symbol, event.ex_date, event.kind))


# --------------------------------------------------------------------------- State Street workbooks

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


class _Capped:
    """Stops a member at MAX_MEMBER real bytes and refuses a document type, so no entity is ever defined."""

    def __init__(self, stream):
        self.stream, self.left, self.head = stream, MAX_MEMBER, b""

    def read(self, size=-1):
        data = self.stream.read(65_536 if size is None or size < 0 else min(size, 65_536))
        self.left -= len(data)
        if self.left < 0:
            raise SourceError("too_large")
        if len(self.head) < 4096:
            self.head += data[:4096]
            if b"<!" in self.head.replace(b"<!--", b""):
                raise SourceError("bad_workbook")
        return data


def _elements(book, name, tag):
    """Every ``tag`` element, parsed in small pieces: one long parse would hold up the engine's thread."""
    with book.open(name) as stream:
        parser = ElementTree.iterparse(_Capped(stream), events=("start", "end"))
        root = None
        for step, element in parser:
            root = element if root is None else root
            if step == "end" and element.tag == _NS + tag:
                yield element
                element.clear()
                root.clear()


def _column(reference) -> int:
    letters = re.match(r"[A-Z]{1,3}", reference or "")
    if not letters:
        raise SourceError("bad_workbook")
    index = 0
    for letter in letters.group():
        index = index * 26 + ord(letter) - 64
    return index - 1


def sheet_rows(content: bytes):
    """The first sheet as {column index: text} rows, read with the standard library only."""
    try:
        with zipfile.ZipFile(BytesIO(content)) as book:
            names = set(book.namelist())
            if "xl/worksheets/sheet1.xml" not in names:
                raise SourceError("bad_workbook")
            shared = ["".join(part.text or "" for part in item.iter(_NS + "t"))
                      for item in _elements(book, "xl/sharedStrings.xml", "si")] if "xl/sharedStrings.xml" in names else []
            rows = []
            for row in _elements(book, "xl/worksheets/sheet1.xml", "row"):
                cells = {}
                for cell in row.iter(_NS + "c"):
                    if cell.get("t") == "inlineStr":
                        text = "".join(part.text or "" for part in cell.iter(_NS + "t"))
                    else:
                        text = cell.findtext(_NS + "v") or ""
                        text = shared[int(text)] if cell.get("t") == "s" and text else text
                    if text.strip():
                        cells[_column(cell.get("r"))] = text.strip()
                if cells:
                    rows.append(cells)
                if len(rows) > MAX_ROWS:
                    raise SourceError("too_large")
            return rows
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, IndexError, ValueError, OSError, RuntimeError,
            NotImplementedError) as error:
        raise error if isinstance(error, SourceError) else SourceError("bad_workbook") from None


def _day(text, pattern) -> str:
    try:
        return iso(datetime.strptime(text, pattern).date().isoformat(), required=True)
    except (ValueError, TypeError):
        raise SourceError("bad_date") from None


def _day_or_unknown(text, pattern) -> str | None:
    """Payment and record dates are not needed to know a distribution. The workbook has typing errors in some (the
    year 3026), which become unknown."""
    try:
        return _day(text, pattern) if text else None
    except SourceError:
        return None


def _header(rows, wanted):
    for index, row in enumerate(rows[:12]):
        names = {re.sub(r"\s+", " ", text).upper(): column for column, text in row.items()}
        if wanted <= set(names):
            return index, names
    raise SourceError("format_changed")


def published(last_modified: str | None) -> datetime | None:
    try:
        value = parsedate_to_datetime(last_modified or "")
        return value.astimezone(UTC) if value.tzinfo else None
    except (TypeError, ValueError):
        return None


def issuer_distributions(content: bytes, through: str, last_modified: datetime | None = None):
    """The State Street workbook: ({symbol: (events, coverage ranges)}, last answered date, symbols left out).

    ``through`` is the last date the caller accepts (the day before the download). The file never answers past its own
    publication: up to the New York date it was published when a row of that date or later is in it, otherwise up to the
    day before.

    A fund with a row that cannot be read is left out whole, so what is stored of it stays. That includes a blank
    DIVIDEND cell: the real file (13,620 rows, December 2026) never has one and writes a zero as a number. Blank capital
    gains are normal there and mean none."""
    rows = sheet_rows(content)
    at, names = _header(rows, {"TICKER", "EX-DATE", "RECORD DATE", "PAYABLE DATE", "DIVIDEND ($)",
                               "SHORT TERM CAPITAL GAIN ($)", "LONG TERM CAPITAL GAIN ($)", "FREQUENCY"})
    found, broken = {}, set()
    for row in rows[at + 1:]:
        symbol, ex_text = row.get(names["TICKER"], ""), row.get(names["EX-DATE"], "")
        if not symbol and not ex_text:
            continue        # the disclosures below the table
        if not re.fullmatch(r"[A-Z]{1,5}", symbol):
            raise SourceError("format_changed")
        try:
            ex_date = _day(ex_text, "%m/%d/%Y")
            pay, record = (row.get(names[key]) for key in ("PAYABLE DATE", "RECORD DATE"))
            if not row.get(names["DIVIDEND ($)"]):
                raise SourceError("bad_number")
            cash = sum(number(row.get(names[key]) or 0, top=MAX_CASH) for key in
                       ("DIVIDEND ($)", "SHORT TERM CAPITAL GAIN ($)", "LONG TERM CAPITAL GAIN ($)"))
            entry = (ex_date, row.get(names["FREQUENCY"], "").lower(), Event(
                symbol, DISTRIBUTION, ex_date, cash=round(cash, 10), currency="USD",
                pay_date=_day_or_unknown(pay, "%m/%d/%Y"), record_date=_day_or_unknown(record, "%m/%d/%Y")))
        except SourceError:
            broken.add(symbol)
            continue
        found.setdefault(symbol, []).append(entry)
    if len(found) < 20 or "SPY" not in found or min(found["SPY"])[0] > "1994":
        raise SourceError("incomplete_file")
    newest = max(entry[0] for entries in found.values() for entry in entries)
    if last_modified is None:
        through = min(through, newest)
    else:
        day = last_modified.astimezone(EASTERN).date().isoformat()
        through = min(through, day, max(newest, shift(day, -1)))
    result = {}
    for symbol, entries in found.items():
        if symbol in broken:
            continue
        entries.sort(key=lambda entry: entry[0])
        pause, longest = CADENCE.get(entries[-1][1], CADENCE["quarterly"])
        days = sorted({entry[0] for entry in entries})
        ranges, start = [], days[0]
        for before, after in zip(days, days[1:]):
            if shift(before, longest) < after:
                ranges.append((start, before))
                start = after
        end = max(days[-1], through) if shift(days[-1], pause) >= through else days[-1]
        if start <= min(end, through):
            ranges.append((start, min(end, through)))
        # A listed amount of zero answers for its date but is not a distribution.
        result[symbol] = (combine(entry[2] for entry in entries if entry[2].cash > 0),
                          [(lo, min(hi, through)) for lo, hi in ranges if lo <= through])
    return result, through, broken


def _next_session(before: str, day: str) -> bool:
    """Whether ``day`` is a trading day and the first one after ``before``."""
    at, last = date.fromisoformat(before) + timedelta(days=1), date.fromisoformat(day)
    while at < last and not session_bounds(at):
        at += timedelta(days=1)
    return at == last and session_bounds(last) is not None


def issuer_splits(content: bytes, symbol: str, through: str):
    """(split events, coverage ranges) from one fund's NAV history. See the module text for the rule."""
    rows = sheet_rows(content)
    ticker = next((row.get(1) for row in rows[:4] if row.get(0, "").upper().startswith("TICKER")), None)
    if ticker != symbol:
        raise SourceError("wrong_fund")
    at, names = _header(rows, {"DATE", "NAV", "SHARES OUTSTANDING"})
    days = {}
    for row in rows[at + 1:]:
        if names["NAV"] not in row:
            continue        # the disclosures below the table
        day = _day(row.get(names["DATE"]), "%d-%b-%Y")
        shares = row.get(names["SHARES OUTSTANDING"], "-")
        nav, shares = number(row[names["NAV"]]), 0. if shares == "-" else number(shares)     # "-" before June 2006
        if nav <= 0 or day in days:
            raise SourceError("bad_number")
        days[day] = (nav, shares)
    series = [entry for entry in sorted(days.items()) if entry[0] <= through]
    if len(series) < 2:
        raise SourceError("incomplete_file")
    events, ranges, start = [], [], series[0][0]
    for (before, (nav_a, shares_a)), (day, (nav_b, shares_b)) in zip(series, series[1:]):
        nav, shares = nav_b / nav_a, shares_b / shares_a if shares_a and shares_b else None
        gap = (date.fromisoformat(day) - date.fromisoformat(before)).days > 10
        if abs(nav - 1) < .16 and not gap:
            continue
        if shares and not gap:
            factor = min(SPLIT_FACTORS, key=lambda f: abs(log(nav * f)) + abs(log(shares / f)))
            if abs(nav * factor - 1) <= .10 and abs(shares / factor - 1) <= .10:
                if not _next_session(before, day):      # a row is missing, so the split may belong to another day
                    ranges.append((start, before))
                    start = shift(day, 1)
                    continue
                old, new = (1, factor) if factor >= 1 else (1 / factor, 1)
                old, new = (2, 3) if factor == 1.5 else (3, 2) if factor == 1 / 1.5 else (round(old), round(new))
                events.append(Event(symbol, SPLIT, day, split_from=float(old), split_to=float(new)))
                continue
        # A crash moves the NAV alone. Unexplained: the shares are unknown or move the other way by a similar factor, or
        # the jump is larger than any market move.
        if gap or not shares or not .60 < nav < 1.70 or abs(nav * shares - 1) <= .08:
            ranges.append((start, before))
            start = shift(day, 1)
    if start <= series[-1][0]:
        ranges.append((start, series[-1][0]))
    return events, ranges


# --------------------------------------------------------------------------- Massive

MASSIVE = {DISTRIBUTION: ("/stocks/v1/dividends", "ex_dividend_date"), SPLIT: ("/stocks/v1/splits", "execution_date")}


def massive_symbol(symbol: str) -> str | None:
    """Massive's spelling of a US stock symbol (BRK.B), or None for one that cannot be translated safely."""
    match = re.fullmatch(r"([A-Z]{1,5})(?:[./-]([A-Z]))?", symbol)
    return match and (f"{match[1]}.{match[2]}" if match[2] else match[1])


def massive_params(kind: str, symbols, start: str) -> dict:
    field = MASSIVE[kind][1]
    return {"ticker.any_of": ",".join(symbols), f"{field}.gte": start, "sort": f"{field}.asc", "limit": 5000}


def massive_events(kind: str, body, spelled: dict[str, str], start: str, through: str):
    """(events, coverage end, symbols with an unreadable row). A cut-off page answers only before its last date."""
    rows = body.get("results") if isinstance(body, dict) and body.get("status") == "OK" else None
    if not isinstance(rows, list):
        raise SourceError("malformed")
    field, events, broken, seen, last = MASSIVE[kind][1], [], set(), set(), start
    for row in rows:
        symbol = spelled.get(row.get("ticker")) if isinstance(row, dict) else None
        if symbol is None:
            raise SourceError("malformed")
        if row.get("id") is not None:
            if row["id"] in seen:
                continue
            seen.add(row["id"])
        try:
            day = iso(row.get(field), required=True)
            last = max(last, day)
            if day < start:
                raise SourceError("bad_date")
            if kind == SPLIT:
                old, new = (number(row.get(key), top=1e6) for key in ("split_from", "split_to"))
                if not old or not new:
                    raise SourceError("bad_number")
                events.append(Event(symbol, kind, day, split_from=old, split_to=new))
                continue
            currency = row.get("currency")
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
                raise SourceError("bad_currency")
            if cash := number(row.get("cash_amount"), top=MAX_CASH):
                events.append(Event(symbol, kind, day, cash=cash, currency=currency, pay_date=iso(row.get("pay_date")),
                                    record_date=iso(row.get("record_date")), declared_at=iso(row.get("declaration_date"))))
        except SourceError:
            broken.add(symbol)
    if body.get("next_url"):
        through = min(through, shift(last, -1))
        events = [event for event in events if event.ex_date <= through]
    return combine(event for event in events if event.symbol not in broken), through, broken


# --------------------------------------------------------------------------- Webull

FUND_DIVIDENDS = "/market-data/fundamentals/fund-dividends/get"
FUND_SPLITS = "/market-data/fundamentals/fund-splits/get"
DIVIDEND_CALENDAR = "/market-data/fundamentals/dividend-calendars/list"
WEBULL_ROUTES = (FUND_DIVIDENDS, FUND_SPLITS, DIVIDEND_CALENDAR)
_CASH_TYPES = {"CASH_DIVIDEND", "RETURN_OF_CAPITAL", "TRUST_INCOME_DISTRIBUTION"}


def _table(rows, limit=2000):
    if not isinstance(rows, list) or len(rows) > limit or any(not isinstance(row, dict) for row in rows):
        raise SourceError("malformed")
    return rows


def _announced(value) -> str | None:
    """Webull writes 1900-01-01 for an unknown announcement. The dates that move money stay strict."""
    unknown = isinstance(value, str) and value[:10] == "1900-01-01" and value[10:11] in ("", "T")
    return None if unknown else iso(value)


def webull_fund_dividends(rows, symbol: str) -> list[Event]:
    events = [Event(symbol, DISTRIBUTION, iso(row.get("share_date"), required=True),
                    cash=number(row.get("dps"), top=MAX_CASH), currency="USD", pay_date=iso(row.get("pay_date")),
                    record_date=iso(row.get("record_date")), declared_at=_announced(row.get("publish_date")), basis="unverified")
              for row in _table(rows)]
    return combine(event for event in events if event.cash)


def webull_fund_splits(rows, symbol: str) -> list[Event]:
    """The example in the documentation (MERGE, from 1 to 2) reads both ways, so the type decides the direction."""
    events = []
    for row in _table(rows):
        low, high = sorted(number(row.get(key), top=1e6) for key in ("from", "to"))
        if not low or low == high or row.get("split_type") not in ("SPLIT", "MERGE"):
            raise SourceError("malformed")
        old, new = (low, high) if row["split_type"] == "SPLIT" else (high, low)
        events.append(Event(symbol, SPLIT, iso(row.get("split_date"), required=True), split_from=old, split_to=new))
    return combine(events)


def webull_calendar(rows, symbol: str) -> list[Event]:
    events = []
    for row in _table(rows):
        if row.get("symbol") != symbol or not re.fullmatch(r"[A-Z]{3}", str(row.get("currency") or "")):
            raise SourceError("malformed")
        if cash := number(row.get("amount"), top=MAX_CASH):
            events.append(Event(
                symbol, DISTRIBUTION, iso(row.get("ex_div_date"), required=True), cash=cash, currency=row["currency"],
                pay_date=iso(row.get("pay_date")), record_date=iso(row.get("record_date")),
                declared_at=iso(row.get("declare_date")), basis="unverified",
                note=None if row.get("div_type") in _CASH_TYPES else "Webull does not list this as a cash distribution."))
    return combine(events)
