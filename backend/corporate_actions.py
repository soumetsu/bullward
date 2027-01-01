"""Distributions and splits for Schwab bars and the SPY benchmark (Prompt 101). Tier 2 only, never in the fast loop.

``load_actions(db_path, symbols, start_date, end_date)`` is what the Lab and the benchmark read. ``run(db_path)`` is the
backend task that fills the store, and ``import_csv`` the manual way in. Schwab stays the only price source: nothing
here reads or writes a price from anywhere else.

Sources, best first (readers and evidence in corporate_action_sources.py):

1. ``issuer``  State Street's public files, daily: all SPDR funds, SPY since March 1993. For distributions its list
   decides alone. Splits come from its NAV and share counts since December 2003.
2. ``csv``     a file the user imports, for that profile only, with its origin and the dates it is complete
   for. This is the free way to older history of shares and funds that State Street does not run.
3. ``webull``  read-only market-data GETs, used only when webull.PRODUCTION_ROUTES lists them (see WEBULL_ROUTES).
4. ``massive`` the free plan: two years, at most two requests a night in total, only while news leaves the key alone.

Assumptions, all on the careful side:

* Coverage is separate from events. A date without a covering answer is an error in ``load_actions``, never "no
  distribution". A file answers up to its publication, not up to the download. Today is open until this evening
  (Massive, after 20:00 New York) or tomorrow morning (all others).
* Amounts are stored as paid. Schwab's candles are split-adjusted, so ``load_actions`` divides an amount by every later
  split up to now and returns a split factor of 1. Without split coverage from the first date to yesterday, or with
  candles of the used interval cached before a split, that conversion is not safe and is reported.
* An issuer pause between ex-dates that is longer than the fund's normal rhythm is a hole, not proof of no payment.
* Amounts are gross. Dates are New York dates. ``declared_at`` is filled only when the source says it (the issuer does
  not), and ``first_seen_at`` is when this database first had the row, so neither may be read as the other.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing, contextmanager
import csv
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from io import StringIO
import logging
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import httpx2 as httpx

from . import corporate_action_sources as sources
from .corporate_action_sources import DISTRIBUTION, SPLIT, Event, SourceError, shift
from .database import BUSY_TIMEOUT_MS
from .settings import setting
from .timeframes import EASTERN, session_bounds

log = logging.getLogger(__name__)

ENABLE_NAME = "BULLWARD_CORPORATE_ACTIONS"
PRECEDENCE = ("issuer", "csv", "webull", "massive")
KINDS = (DISTRIBUTION, SPLIT)
SYMBOL = re.compile(r"[A-Z][A-Z0-9./-]{0,15}")
# Stored Schwab bars behind each candle interval: the Lab builds hours from 30- or 15-minute bars.
INTERVALS = {"1d": ("1d",), "1m": ("1m",), "5m": ("5m",), "15m": ("15m",), "30m": ("30m",), "1h": ("1h", "30m", "15m")}

STARTUP_SECONDS = 60.0
IDLE_SECONDS = 900.0
SOON_SECONDS = 120.0
ISSUER_PAUSE = 2.0
WEBULL_PAUSE = 2.0
DOWNLOAD_SECONDS = 60.0
RETRY_AFTER = timedelta(hours=1)
MAX_ATTEMPTS = 4                    # per source file and day
WEBULL_SYMBOLS = 40                 # per day
WEBULL_PAGES = 20
NIGHTLY_REQUESTS = 2                # Massive, everything included; the table's CHECK enforces it too
MASSIVE_SYMBOLS = 400
MASSIVE_DAYS = 728                  # the free plan answers for two years
ENTITLEMENT_WAIT = timedelta(days=7)
NIGHT_START, NIGHT_END = 20, 6      # New York hours in which Massive may be asked, after the news day
CHUNK = 25                          # symbols per write transaction

CSV_COLUMNS = ("symbol", "kind", "ex_date", "pay_date", "record_date", "declared_date", "cash_amount", "currency",
               "split_from", "split_to")
MAX_CSV_ROWS = 5000


class ImportProblem(ValueError):
    def __init__(self, problems):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__(" ".join(self.problems[:3]))


# --------------------------------------------------------------------------- database

@contextmanager
def _reader(db_path):
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=BUSY_TIMEOUT_MS / 1000)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        yield connection


@contextmanager
def _writer(db_path):
    with closing(sqlite3.connect(Path(db_path), timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


def _has(connection, table):
    found = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return found is not None


def _utc(value=None) -> datetime:
    value = value or datetime.now(UTC)
    if value.tzinfo is None:
        raise ValueError("A time with its zone is needed.")
    return value.astimezone(UTC)


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds")


def _today(now: datetime) -> str:
    return _utc(now).astimezone(EASTERN).date().isoformat()


def last_answerable_day(now: datetime) -> str:
    """Yesterday in New York: no source answers for a day before the next one."""
    return shift(_today(now), -1)


def profile_exists(db_path, profile_id: str) -> bool:
    with _reader(db_path) as connection:
        return connection.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (profile_id,)).fetchone() is not None


def _merged(ranges):
    result = []
    for lo, hi in sorted(ranges):
        if result and lo <= shift(result[-1][1], 1):
            result[-1][1] = max(result[-1][1], hi)
        else:
            result.append([lo, hi])
    return [tuple(entry) for entry in result]


_FIELDS = ("cash", "currency", "split_from", "split_to", "pay_date", "record_date", "declared_at", "basis", "note")


# The shared sources, and one profile's imports. Bound to NULL it matches no import.
_OWN = "(source<>'csv' OR profile_id=?)"


def _store(connection, fetch_id, source, at, event: Event, profile_id=None):
    connection.execute(
        f"""INSERT INTO corp_action_events (symbol, kind, ex_date, source, profile_id, {', '.join(_FIELDS)}, fetch_id,
                                            first_seen_at)
            VALUES ({', '.join('?' * (len(_FIELDS) + 7))})""",
        (event.symbol, event.kind, event.ex_date, source, profile_id, *(getattr(event, name) for name in _FIELDS),
         fetch_id, at))


def _close_row(connection, row_id, fetch_id, at):
    connection.execute("UPDATE corp_action_events SET superseded_at=?, superseded_by=? WHERE id=?", (at, fetch_id, row_id))


def _apply(connection, fetch_id, source, at, symbol, kind, events, ranges, entitlement, *, snapshot, replace):
    """Store one symbol's answer from a shared source, never an import. Returns (added, corrected, withdrawn), or None
    when a snapshot would drop so many known rows that a damaged file is more likely than that many withdrawals. Then
    nothing of it is used."""
    active = {row["ex_date"]: row for row in connection.execute(
        "SELECT * FROM corp_action_events WHERE symbol=? AND kind=? AND source=? AND superseded_at IS NULL",
        (symbol, kind, source))}
    fresh = {event.ex_date: event for event in events}
    gone = [day for day in active if day not in fresh and any(lo <= day <= hi for lo, hi in ranges)] if snapshot else []
    if len(gone) > max(2, len(active) // 20):
        return None
    added = corrected = 0
    for day, event in fresh.items():
        known = active.get(day)
        if known is not None and all(known[name] == getattr(event, name) for name in _FIELDS):
            continue
        if known is not None:
            _close_row(connection, known["id"], fetch_id, at)
        _store(connection, fetch_id, source, at, event)
        added, corrected = added + (known is None), corrected + (known is not None)
    for day in gone:
        _close_row(connection, active[day]["id"], fetch_id, at)
    if ranges or replace:
        old = [] if replace else [(row[0], row[1]) for row in connection.execute(
            "SELECT start_date, end_date FROM corp_action_coverage WHERE symbol=? AND kind=? AND source=?",
            (symbol, kind, source))]
        connection.execute("DELETE FROM corp_action_coverage WHERE symbol=? AND kind=? AND source=?", (symbol, kind, source))
        connection.executemany("INSERT INTO corp_action_coverage VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)", [
            (symbol, kind, source, fetch_id, lo, hi, entitlement, at) for lo, hi in _merged([*old, *ranges])])
    return added, corrected, len(gone)


def _begin(connection, fetch_id, source, dataset, origin, at, status, *, detail="", digest=None, published=None, profile=None):
    connection.execute(
        """INSERT INTO corp_action_fetches (id, source, dataset, profile_id, origin, sha256, published_at, started_at, status, detail)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (fetch_id, source, dataset, profile, origin, digest, published, at, status, detail))


def _failed(db_path, source, dataset, origin, now, status, detail):
    with _writer(db_path) as connection:
        _begin(connection, uuid4().hex, source, dataset, origin, _stamp(now), status, detail=detail)


def _save(db_path, source, dataset, origin, now, items, *, entitlement, replace=False, content=None, published=None,
          partial="") -> str:
    """Write one answer in short transactions. ``items`` are (symbol, kind, events, coverage ranges)."""
    fetch_id, at, refused = uuid4().hex, _stamp(now), []
    totals = [0, 0, 0]
    with _writer(db_path) as connection:        # "partial" until everything is in, should the process end half way
        _begin(connection, fetch_id, source, dataset, origin, at, "partial", detail="interrupted",
               digest=sha256(content).hexdigest() if content is not None else None,
               published=published and _stamp(published))
    for index in range(0, len(items), CHUNK):
        with _writer(db_path) as connection:
            for symbol, kind, events, ranges in items[index:index + CHUNK]:
                counts = _apply(connection, fetch_id, source, at, symbol, kind, events, ranges, entitlement,
                                snapshot=True, replace=replace)
                if counts is None:
                    refused.append(symbol)
                else:
                    totals = [a + b for a, b in zip(totals, counts)]
    detail = partial or ("too_many_withdrawals: " + ",".join(refused[:20]) if refused else "")
    status = "partial" if detail else "ok"
    detail = detail or (f"rows_no_longer_listed: {totals[2]}" if totals[2] else "")
    with _writer(db_path) as connection:
        connection.execute("UPDATE corp_action_fetches SET status=?, detail=?, added=?, corrected=?, withdrawn=? WHERE id=?",
                           (status, detail, *totals, fetch_id))
    return status


def _attempts(db_path, source, dataset, since) -> list[tuple[str, str]]:
    with _reader(db_path) as connection:
        return [tuple(row) for row in connection.execute(
            """SELECT started_at, status FROM corp_action_fetches WHERE source=? AND dataset=? AND started_at>=?
               ORDER BY started_at DESC LIMIT 20""", (source, dataset, _stamp(since)))]


def _day_start(now) -> datetime:
    """06:00 New York of the running collection day. State Street's files of a day are there by then."""
    day = (_utc(now).astimezone(EASTERN) - timedelta(hours=6)).date()
    return datetime.combine(day, time(6), EASTERN)


def _due(db_path, source, dataset, now) -> bool:
    tries = _attempts(db_path, source, dataset, _day_start(now))
    return not tries or (all(status != "ok" for _, status in tries) and len(tries) < MAX_ATTEMPTS
                         and tries[0][0] <= _stamp(_utc(now) - RETRY_AFTER))


def wanted_symbols(db_path) -> list[str]:
    """SPY and every symbol with cached Schwab bars. Index seeks only, never a scan of the bars."""
    found = []
    with _reader(db_path) as connection:
        if _has(connection, "history_bars"):
            marks = ",".join("?" * len(INTERVALS))
            row = connection.execute("SELECT min(symbol) FROM history_bars").fetchone()
            while row[0] is not None:
                if connection.execute(f"SELECT 1 FROM history_bars WHERE symbol=? AND interval IN ({marks}) "
                                      "AND source='schwab' LIMIT 1", (row[0], *INTERVALS)).fetchone():
                    found.append(row[0])
                row = connection.execute("SELECT min(symbol) FROM history_bars WHERE symbol>?", (row[0],)).fetchone()
    return list(dict.fromkeys(["SPY", *(symbol for symbol in found if SYMBOL.fullmatch(symbol))]))


def _covered_by(db_path, source, kind) -> dict[str, str]:
    """{symbol: when this source last answered}"""
    with _reader(db_path) as connection:
        return dict(connection.execute("SELECT symbol, max(verified_at) FROM corp_action_coverage "
                                       "WHERE source=? AND kind=? GROUP BY symbol", (source, kind)).fetchall())


# --------------------------------------------------------------------------- State Street

async def _download(path: str) -> tuple[bytes, datetime | None]:
    """One public State Street file over the news module's pooled client. The host is fixed and no key is sent."""
    from . import news
    client = news._get_async_client(news._transport_override[0])
    content = bytearray()
    try:
        async with asyncio.timeout(DOWNLOAD_SECONDS):
            async with client.stream("GET", sources.ISSUER_HOST + path, timeout=httpx.Timeout(20.0, connect=5.0),
                                     follow_redirects=False) as response:
                if response.status_code != 200:
                    raise SourceError(f"http_{response.status_code}")
                async for part in response.aiter_bytes():
                    content += part
                    if len(content) > sources.MAX_DOWNLOAD:
                        raise SourceError("too_large")
                return bytes(content), sources.published(response.headers.get("last-modified"))
    except TimeoutError:
        raise SourceError("timeout") from None
    except httpx.TimeoutException:
        raise SourceError("timeout") from None
    except httpx.HTTPError:
        raise SourceError("network") from None


def _last_session(through: str) -> str:
    day = date.fromisoformat(through)
    for _ in range(10):
        if session_bounds(day):
            break
        day -= timedelta(days=1)
    return day.isoformat()


async def sync_issuer(db_path, *, now=None, download=None, pause=ISSUER_PAUSE) -> dict:
    """The distribution workbook and one NAV file per needed fund, each at most once a day (failures: four tries)."""
    download, result = download or _download, {}

    async def take(dataset, path, read):
        at = _utc(now)
        if not await asyncio.to_thread(_due, db_path, "issuer", dataset, at):
            return
        through = shift(_today(at), -1)
        try:
            content, published = await download(path)
            items, partial = await asyncio.to_thread(read, content, through, published)
        except SourceError as error:
            result[dataset] = str(error)
            await asyncio.to_thread(_failed, db_path, "issuer", dataset, path, at, "error", str(error))
        else:
            result[dataset] = await asyncio.to_thread(
                _save, db_path, "issuer", dataset, path, at, items, entitlement="public_issuer_file", replace=True,
                content=content, published=published, partial=partial)
        await asyncio.sleep(pause)

    def workbook(content, through, published):
        funds, answered, broken = sources.issuer_distributions(content, through, published)
        late = "file_not_current" if answered < _last_session(through) else ""       # tried again later in the day
        return ([(symbol, DISTRIBUTION, events, ranges) for symbol, (events, ranges) in funds.items()],
                "unreadable_rows: " + ",".join(sorted(broken)[:20]) if broken else late)

    await take("distributions", sources.ISSUER_DISTRIBUTIONS, workbook)
    funds = await asyncio.to_thread(_covered_by, db_path, "issuer", DISTRIBUTION)
    for symbol in await asyncio.to_thread(wanted_symbols, db_path):
        if symbol not in funds and symbol != "SPY" or not re.fullmatch(r"[A-Z]{1,5}", symbol):
            continue

        def history(content, through, _published, symbol=symbol):
            events, ranges = sources.issuer_splits(content, symbol, through)
            late = not ranges or ranges[-1][1] < _last_session(through)
            return [(symbol, SPLIT, events, ranges)], "nav_not_current" if late else ""

        await take(f"nav:{symbol}", sources.ISSUER_NAV.format(symbol.lower()), history)
    return result


# --------------------------------------------------------------------------- Webull

async def sync_webull(db_path, *, now=None, request=None, pause=WEBULL_PAUSE) -> str:
    """Read-only distribution and fund split history for symbols that State Street does not cover, once a day each.

    Goes through webull.market_request_async and so through its fence: until these three GET routes are listed in
    webull.PRODUCTION_ROUTES nothing is sent."""
    from . import webull
    if request is None:
        if not all(("GET", path) in webull.PRODUCTION_ROUTES for path in sources.WEBULL_ROUTES):
            return "not_enabled"
        request = webull.market_request_async
    at = _utc(now)
    through = shift(_today(at), -1)
    issuer = await asyncio.to_thread(_covered_by, db_path, "issuer", DISTRIBUTION)
    seen = await asyncio.to_thread(_covered_by, db_path, "webull", DISTRIBUTION)
    symbols = [symbol for symbol in await asyncio.to_thread(wanted_symbols, db_path) if symbol not in issuer
               and symbol != "SPY" and re.fullmatch(r"[A-Z]{1,5}", symbol)]
    for old in await asyncio.to_thread(_attempts, db_path, "webull", "access", at - ENTITLEMENT_WAIT):
        if old[1] == "not_entitled":
            return "not_entitled"
    done = 0
    for symbol in sorted(symbols, key=lambda symbol: seen.get(symbol, "")):
        if done >= WEBULL_SYMBOLS:
            break
        if not await asyncio.to_thread(_due, db_path, "webull", symbol, at):
            continue
        done += 1
        try:
            items = await _webull_symbol(request, symbol, through, pause)
        except webull.WebullError as error:
            if error.status in ("unconfigured", "production_path_blocked"):
                return error.status
            refused = error.status in ("subscription", "forbidden")
            await asyncio.to_thread(_failed, db_path, "webull", "access" if refused else symbol, "fundamentals", at,
                                    "not_entitled" if refused else "throttled" if error.status == "limited" else "error",
                                    error.status)
            if refused or error.status in ("limited", "unauthorized", "token"):
                return "not_entitled" if refused else error.status
        except SourceError as error:
            await asyncio.to_thread(_failed, db_path, "webull", symbol, "fundamentals", at, "error", str(error))
        else:
            await asyncio.to_thread(_save, db_path, "webull", symbol, "fundamentals", at, items,
                                    entitlement="webull_market_data")
    return "ok" if done else "current"


async def _webull_symbol(request, symbol, through, pause):
    async def ask(path, **extra):
        answer = await request(path, {"symbol": symbol, "category": "US_STOCK", **extra})
        await asyncio.sleep(pause)
        return answer

    rows, key, keys = [], None, set()
    for _ in range(WEBULL_PAGES):
        page = await ask(sources.FUND_DIVIDENDS, **({"pagination_key": key} if key else {}))
        if not isinstance(page, dict):
            raise SourceError("malformed")
        rows += sources._table(page.get("data") or [])
        key = page.get("pagination_key")
        if not key:
            break
        if not isinstance(key, str) or len(key) > 1000 or key in keys:
            raise SourceError("malformed")
        keys.add(key)
    else:
        raise SourceError("too_many_pages")
    events = sources.webull_fund_dividends(rows, symbol)
    fund = bool(events)
    if not fund:        # a share, or a fund without distributions: only the listed calendar rows answer for their span
        events = sources.webull_calendar(await ask(sources.DIVIDEND_CALENDAR), symbol)
    first = min((event.ex_date for event in events), default=None)
    ranges = [(first, through)] if first and first <= through else []
    items = [(symbol, DISTRIBUTION, events, ranges)] if events else []
    if fund:            # an empty split list counts only for a fund that Webull evidently knows
        items.append((symbol, SPLIT, sources.webull_fund_splits(await ask(sources.FUND_SPLITS), symbol), ranges))
    return items


# --------------------------------------------------------------------------- Massive

def massive_night(now) -> str | None:
    """The night's name (the New York date it began on), or None outside 20:00 to 06:00."""
    local = _utc(now).astimezone(EASTERN)
    if NIGHT_END <= local.hour < NIGHT_START:
        return None
    return (local - timedelta(hours=12)).date().isoformat()


def _reserve(db_path, night) -> bool:
    with _writer(db_path) as connection:
        connection.execute("INSERT OR IGNORE INTO corp_action_budget (provider, night) VALUES ('massive', ?)", (night,))
        return connection.execute("UPDATE corp_action_budget SET used=used+1 WHERE provider='massive' AND night=? "
                                  "AND used<? AND closed IS NULL", (night, NIGHTLY_REQUESTS)).rowcount == 1


def _release(db_path, night):
    """Only for a request that was certainly not sent."""
    with _writer(db_path) as connection:
        connection.execute("UPDATE corp_action_budget SET used=used-1 WHERE provider='massive' AND night=? AND used>0", (night,))


def _close_night(db_path, night, reason):
    with _writer(db_path) as connection:
        connection.execute("UPDATE corp_action_budget SET closed=? WHERE provider='massive' AND night=?", (reason, night))


def _budget(db_path, night) -> dict:
    with _reader(db_path) as connection:
        row = connection.execute("SELECT used, closed FROM corp_action_budget WHERE provider='massive' AND night=?",
                                 (night,)).fetchone()
    return {"night": night, "used": row["used"] if row else 0, "allowed": NIGHTLY_REQUESTS, "closed": row and row["closed"]}


def _massive_plan(db_path, now, night):
    """(kind, {Massive spelling: symbol}) of the next useful request, or None."""
    began = datetime.combine(date.fromisoformat(night), time(12), EASTERN)
    issuer, plan = _covered_by(db_path, "issuer", DISTRIBUTION), []
    symbols = wanted_symbols(db_path)
    for kind in (SPLIT, DISTRIBUTION):
        tonight = _attempts(db_path, "massive", kind, began)
        if any(status in ("ok", "partial") for _, status in tonight) or any(
                status == "not_entitled" for _, status in _attempts(db_path, "massive", kind, _utc(now) - ENTITLEMENT_WAIT)):
            continue
        seen = _covered_by(db_path, "massive", kind)
        need = sorted((symbol for symbol in symbols if kind == SPLIT or symbol not in issuer),
                      key=lambda symbol: seen.get(symbol, ""))
        spelled = {}
        for symbol in need:
            if (name := sources.massive_symbol(symbol)) and len(spelled) < MASSIVE_SYMBOLS:
                spelled.setdefault(name, symbol)
        if spelled:
            plan.append(((len(tonight), max(seen.get(symbol, "") for symbol in need)), kind, spelled))
    # A failed request is not repeated before the other kind had its turn. Then the kind answered longest ago goes first.
    return min(plan, key=lambda entry: entry[0])[1:] if plan else None


async def sync_massive(db_path, *, now=None) -> str:
    """At most one request. ``run`` calls again a little later while the night's allowance is not used up."""
    from . import news
    if not news.configured():
        return "unconfigured"
    at = _utc(now)
    night = massive_night(at)
    if night is None:
        return "daytime"
    state = await asyncio.to_thread(_budget, db_path, night)
    if state["used"] >= NIGHTLY_REQUESTS or state["closed"]:
        return "night_done"
    plan = await asyncio.to_thread(_massive_plan, db_path, at, night)
    if plan is None:
        return "current"
    if not news.provider_idle():
        return "news_first"
    if not await asyncio.to_thread(_reserve, db_path, night):
        return "night_done"
    kind, spelled = plan
    path = sources.MASSIVE[kind][0]
    # Asked after 20:00, so the day the night began on is over and its ex-dates have long been announced.
    start, through = shift(_today(at), -MASSIVE_DAYS), night

    async def fail(status, detail):
        await asyncio.to_thread(_failed, db_path, "massive", kind, path, at, status, detail)
        return status

    try:
        response = await news.idle_get(path, sources.massive_params(kind, spelled, start))
    except httpx.TimeoutException:
        return await fail("error", "timeout")
    except httpx.HTTPError:
        return await fail("error", "network")
    if response is None:        # news took the key in between
        await asyncio.to_thread(_release, db_path, night)
        return "news_first"
    if response.status_code == 429:
        await asyncio.to_thread(_close_night, db_path, night, "throttled")
        return await fail("throttled", "http_429")
    if response.status_code != 200:
        return await fail("not_entitled" if response.status_code in (401, 402, 403) else "error", f"http_{response.status_code}")

    def read():
        if len(response.content) > sources.MAX_DOWNLOAD:
            raise SourceError("too_large")
        try:
            body = response.json()
        except ValueError:
            raise SourceError("malformed") from None
        events, end, broken = sources.massive_events(kind, body, spelled, start, through)
        ranges = [(start, end)] if start <= end else []
        by_symbol = {symbol: [] for symbol in spelled.values() if symbol not in broken}
        for event in events:
            by_symbol[event.symbol].append(event)
        items = [(symbol, kind, found, ranges) for symbol, found in by_symbol.items()]
        partial = "page_cut_off" if end < through else "unreadable_rows: " + ",".join(sorted(broken)[:20]) if broken else ""
        return _save(db_path, "massive", kind, path, at, items, entitlement="massive_free_two_years",
                     content=response.content, partial=partial)

    try:
        return await asyncio.to_thread(read)
    except SourceError as error:
        return await fail("error", str(error))


# --------------------------------------------------------------------------- CSV import

def import_csv(db_path, profile_id: str, text: str, *, origin: str, coverage_start: str | None = None,
               coverage_end: str | None = None, coverage_kinds=(), coverage_symbols=(), dry_run=False, now=None) -> dict:
    """Check and store a CSV with the columns CSV_COLUMNS (symbol, kind and ex_date are required, others by kind).

    Amounts are as paid, per share, before any later split. ``origin`` says where the figures come from; it is only
    text, and an address in it is never opened. The file counts as complete history only for the kinds and dates that
    are named, for the symbols in it and in ``coverage_symbols`` (for one that paid nothing). All or nothing: one bad
    line refuses the file. Importing it again changes nothing.

    Imports belong to their profile: no other profile sees, uses, corrects or withdraws the rows, the claims or the
    origin, and ``conflicts`` compares with the shared sources and this profile's own rows only."""
    at = _utc(now)
    yesterday = shift(_today(at), -1)
    origin = " ".join(origin.split())
    if not 3 <= len(origin) <= 300 or any(ord(letter) < 32 for letter in origin):
        raise ImportProblem("Say where these figures come from (3 to 300 characters).")
    events, problems = _read_csv(text)
    kinds = tuple(dict.fromkeys(coverage_kinds))
    symbols = sorted({event.symbol for event in events} | {str(symbol).strip().upper() for symbol in coverage_symbols})
    if any(not SYMBOL.fullmatch(symbol) for symbol in symbols) or len(symbols) > 500:
        problems.append("The symbols for the complete dates are not valid.")
    if kinds or coverage_start or coverage_end or coverage_symbols:
        try:
            lo, hi = sources.iso(coverage_start, required=True), sources.iso(coverage_end, required=True)
            if not kinds or not set(kinds) <= set(KINDS) or not lo <= hi <= yesterday:
                raise SourceError
        except SourceError:
            problems.append("Complete history needs a kind, a first date and a last date before today.")
    if not events and not kinds:
        problems.append("The file has no rows.")
    if problems:
        raise ImportProblem(problems[:50])
    summary = {"rows": len(events), "symbols": symbols, "added": 0, "corrected": 0, "unchanged": 0, "conflicts": [],
               "batch_id": None, "dry_run": dry_run}
    fetch_id, stamp = uuid4().hex, _stamp(at)

    class _Undo(Exception):
        pass

    try:
        with _writer(db_path) as connection:
            _begin(connection, fetch_id, "csv", "csv", origin, stamp, "ok", profile=profile_id,
                   digest=sha256(text.encode()).hexdigest())
            for event in events:
                rows = connection.execute(
                    f"""SELECT * FROM corp_action_events WHERE symbol=? AND kind=? AND ex_date=? AND superseded_at IS NULL
                        AND {_OWN}""", (event.symbol, event.kind, event.ex_date, profile_id)).fetchall()
                for row in rows:
                    if row["source"] != "csv" and not _agree(row, event.__dict__):
                        summary["conflicts"].append({"symbol": event.symbol, "ex_date": event.ex_date, "source": row["source"]})
                known = next((row for row in rows if row["source"] == "csv"), None)
                if known is not None and all(known[name] == getattr(event, name) for name in _FIELDS):
                    summary["unchanged"] += 1
                    continue
                if known is not None:
                    _close_row(connection, known["id"], fetch_id, stamp)
                _store(connection, fetch_id, "csv", stamp, event, profile_id)
                summary["corrected" if known is not None else "added"] += 1
            if kinds:
                connection.executemany("INSERT INTO corp_action_coverage VALUES (?, ?, 'csv', ?, ?, ?, 'user_attested', ?, ?)",
                                       [(symbol, kind, fetch_id, lo, hi, stamp, profile_id)
                                        for symbol in symbols for kind in kinds])
            connection.execute("UPDATE corp_action_fetches SET added=?, corrected=? WHERE id=?",
                               (summary["added"], summary["corrected"], fetch_id))
            if dry_run:
                raise _Undo
    except _Undo:
        return summary
    return {**summary, "batch_id": fetch_id}


def _read_csv(text):
    problems, events = [], []
    try:
        reader = csv.DictReader(StringIO(text.removeprefix("\ufeff")), strict=True)
        names = [str(name).strip().lower() for name in reader.fieldnames or ()]
        if not {"symbol", "kind", "ex_date"} <= set(names) or set(names) - set(CSV_COLUMNS) or len(set(names)) != len(names):
            return [], ["The first line must name the columns: " + ", ".join(CSV_COLUMNS) + "."]
        reader.fieldnames = names
        for row in reader:
            if len(events) + len(problems) >= MAX_CSV_ROWS:
                return [], [f"A file can have at most {MAX_CSV_ROWS} rows."]
            try:
                events.append(_csv_event(row))
            except (SourceError, ValueError) as error:
                problems.append(f"Line {reader.line_num}: {_CSV_ERRORS.get(str(error), 'the row cannot be read.')}")
    except csv.Error:
        return [], ["This is not a readable CSV file."]
    unique = list(dict.fromkeys(events))
    keys = Counter((event.symbol, event.kind, event.ex_date) for event in unique)
    problems += [f"{symbol} {day}: the file lists two different {kind}s. Add amounts with one ex-date together."
                 for (symbol, kind, day), times in sorted(keys.items()) if times > 1]
    return unique, problems


_CSV_ERRORS = {"width": "the number of columns is not the same as in the first line.",
               "bad_date": "dates must be YYYY-MM-DD.", "bad_number": "an amount or ratio is not a valid number.",
               "symbol": "the symbol is not valid.", "kind": "kind must be distribution or split.",
               "columns": "a distribution needs cash_amount only, a split needs split_from and split_to only.",
               "session": "the ex-date is not a US trading day.", "currency": "the currency must be USD.",
               "order": "the payment, record or declaration date does not fit the ex-date."}


def _csv_event(row) -> Event:
    if None in row or None in row.values():
        raise SourceError("width")
    row = {name: value.strip() for name, value in row.items()}
    get = lambda name: row.get(name) or None        # noqa: E731
    symbol, kind, day = row["symbol"].upper(), row["kind"].lower(), sources.iso(row["ex_date"], required=True)
    if not SYMBOL.fullmatch(symbol):
        raise SourceError("symbol")
    if kind not in KINDS:
        raise SourceError("kind")
    if not session_bounds(date.fromisoformat(day)):
        raise SourceError("session")
    pay, record, declared = (sources.iso(get(name)) for name in ("pay_date", "record_date", "declared_date"))
    # Large special distributions go ex after they are paid, so a payment may come first, but only by a few weeks.
    if (pay and not shift(day, -45) <= pay <= shift(day, 400)) or (record and abs(
            (date.fromisoformat(record) - date.fromisoformat(day)).days) > 60) or (declared and declared > day):
        raise SourceError("order")
    if kind == SPLIT:
        if get("cash_amount") or not get("split_from") or not get("split_to"):
            raise SourceError("columns")
        old, new = sources.number(row["split_from"], top=1e6), sources.number(row["split_to"], top=1e6)
        if not old or not new or old == new:
            raise SourceError("bad_number")
        return Event(symbol, kind, day, split_from=old, split_to=new, pay_date=pay, record_date=record, declared_at=declared)
    if get("split_from") or get("split_to") or not get("cash_amount"):
        raise SourceError("columns")
    if (get("currency") or "USD").upper() != "USD":
        raise SourceError("currency")
    cash = sources.number(row["cash_amount"], top=sources.MAX_CASH)
    if not cash:
        raise SourceError("bad_number")
    return Event(symbol, kind, day, cash=cash, currency="USD", pay_date=pay, record_date=record, declared_at=declared)


def withdraw_import(db_path, profile_id: str, batch_id: str, *, now=None) -> dict | None:
    """Take back one of the profile's own imports, or None when there is no such import. Every claim of complete
    history of this profile that spans a row taken back goes too, so its absence shows as a gap."""
    stamp = _stamp(_utc(now))
    with _writer(db_path) as connection:
        if not connection.execute("SELECT 1 FROM corp_action_fetches WHERE id=? AND source='csv' AND profile_id=? "
                                  "AND status='ok'", (batch_id, profile_id)).fetchone():
            return None
        rows = connection.execute("SELECT id, symbol, kind, ex_date FROM corp_action_events WHERE fetch_id=? "
                                  "AND superseded_at IS NULL", (batch_id,)).fetchall()
        for row in rows:
            _close_row(connection, row["id"], batch_id, stamp)
            connection.execute("DELETE FROM corp_action_coverage WHERE source='csv' AND profile_id=? AND symbol=? AND kind=? "
                               "AND start_date<=? AND end_date>=?",
                               (profile_id, row["symbol"], row["kind"], row["ex_date"], row["ex_date"]))
        connection.execute("DELETE FROM corp_action_coverage WHERE source='csv' AND fetch_id=?", (batch_id,))
        connection.execute("UPDATE corp_action_fetches SET status='withdrawn', withdrawn=? WHERE id=?", (len(rows), batch_id))
    return {"batch_id": batch_id, "withdrawn": len(rows)}


# --------------------------------------------------------------------------- reading

def _agree(a, b) -> bool:
    """Same figure, allowing for a source that rounds to fewer decimals (at least two)."""
    if a["kind"] == SPLIT:
        return abs(a["split_to"] / a["split_from"] / (b["split_to"] / b["split_from"]) - 1) < 1e-4
    places = [len(repr(round(row["cash"], 10)).partition(".")[2]) for row in (a, b)]
    return a["currency"] == b["currency"] and abs(a["cash"] - b["cash"]) <= .5 * 10 ** -max(2, min(places)) + 1e-9


def _gaps(ranges, start, end):
    """Date ranges in [start, end] that no source answers for and that contain a trading day."""
    found, at = [], start
    for lo, hi in _merged(ranges):
        if lo > end:
            break
        if hi < at:
            continue
        if lo > at:
            found.append((at, shift(lo, -1)))
        at = shift(hi, 1)
    if at <= end:
        found.append((at, end))
    return [(lo, hi) for lo, hi in found if _trades(lo, hi)]


def _trades(lo, hi) -> bool:
    day, last = date.fromisoformat(lo), date.fromisoformat(hi)
    while day <= last:
        if session_bounds(day):
            return True
        day += timedelta(days=1)
    return False


def _choose(rows, coverage, kind, start, end, errors, warnings, symbol):
    """One row per ex-date in [start, end]: the best source's. Doubt goes to ``errors``, or to ``warnings`` where the
    issuer's own distribution list decides."""
    days: dict[str, list] = {}
    for row in rows:
        if row["kind"] == kind and start <= row["ex_date"] <= end:
            days.setdefault(row["ex_date"], []).append(row)
    chosen = {}
    for day, found in sorted(days.items()):
        answering = {source for source, lo, hi in coverage[kind] if lo <= day <= hi}
        best = min(found, key=lambda row: PRECEDENCE.index(row["source"]))
        final = kind == DISTRIBUTION and "issuer" in answering
        silent = answering - {row["source"] for row in found}
        text = None
        if any(not _agree(best, row) for row in found):
            text = f"{symbol}: sources give different figures for the {kind} of {day}."
        elif silent:
            listing, missing = ", ".join(sorted(row["source"] for row in found)), ", ".join(sorted(silent))
            text = f"{symbol}: {listing} lists a {kind} on {day}, {missing} does not."
        if text:
            (warnings if final else errors).append(text)
        if not (final and best["source"] != "issuer"):
            chosen[day] = best
    return chosen


def _split_factor(row):
    return row["split_to"] / row["split_from"]


def _saved_before(connection, symbol, interval, start, before, split) -> bool:
    """Whether a Schwab bar of [start, before) was saved before the split took effect at that day's open."""
    opened = int(session_bounds(date.fromisoformat(split))[0].timestamp() * 1000)
    return connection.execute(
        "SELECT 1 FROM history_bars WHERE symbol=? AND interval=? AND source='schwab' AND ts_ms>=? AND ts_ms<? "
        "AND fetched_at_ms<? LIMIT 1",
        (symbol, interval, _midnight_ms(start), _midnight_ms(before), opened)).fetchone() is not None


def _midnight_ms(day):
    return int(datetime.combine(date.fromisoformat(day), time(), EASTERN).timestamp() * 1000)


def load_actions(db_path, symbols, start_date: str, end_date: str, *, profile_id: str | None = None, interval="1d",
                 price_basis="split_adjusted", now=None, dividend_symbols=None) -> dict:
    """Distributions and splits with an ex-date in [start_date, end_date] for the benchmark and the Lab.

    Returns {"events": {ex_date: {symbol: {"cash", "pay_date", "split"}}}, "errors": [...], "warnings": [...]}. ``cash``
    is US dollars per share on the price basis. With the default basis (Schwab's candles) ``split`` is always 1 and
    dates with only a split are left out. ``price_basis="as_traded"`` is for marks taken live and never adjusted: the
    amount as paid and the share factor (2 for 2-for-1). ``pay_date`` is None when the source does not say.

    For as-traded marks, dividend_symbols can restrict cash verification to prior holders and the benchmark.
    Split verification always covers all requested symbols.
    Imported rows and claims count only for the profile that imported them, so without ``profile_id`` there are none.
    The caller must have checked that the request may use that profile. ``interval`` names the candles that are used with
    the result: those saved before a split are on the old share basis, and each interval is saved on its own.

    Every error means missing or doubtful coverage and must stop a qualification. ``warnings`` are notes about another
    source where the issuer's own list decides. A short read-only call; use a worker thread from async code."""
    if price_basis not in ("split_adjusted", "as_traded"):
        raise ValueError("Unknown price basis.")
    if dividend_symbols is not None and price_basis != "as_traded":
        raise ValueError("Dividend selection requires as-traded prices.")
    if interval not in INTERVALS:
        raise ValueError("Unknown candle interval.")
    try:
        start, end = sources.iso(str(start_date), required=True), sources.iso(str(end_date), required=True)
    except SourceError:
        raise ValueError("Dates must be YYYY-MM-DD.") from None
    if start > end:
        raise ValueError("The first date must not be after the last date.")
    today = _today(_utc(now))
    wanted = list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    cash_wanted = None if dividend_symbols is None else {str(s).strip().upper() for s in dividend_symbols}
    events, errors, warnings = {}, [], []
    with _reader(db_path) as connection:
        if not _has(connection, "corp_action_events"):
            return {"events": {}, "errors": ["Corporate actions are not set up in this database."], "warnings": []}
        bars = price_basis == "split_adjusted" and _has(connection, "history_bars")
        for symbol in wanted:
            if not SYMBOL.fullmatch(symbol):
                errors.append("A symbol is not a US stock or fund symbol.")
                continue
            rows = connection.execute(f"SELECT * FROM corp_action_events WHERE symbol=? AND superseded_at IS NULL "
                                      f"AND ex_date>=? AND {_OWN} ORDER BY ex_date", (symbol, start, profile_id)).fetchall()
            coverage = {kind: [] for kind in KINDS}
            for row in connection.execute("SELECT kind, source, start_date, end_date FROM corp_action_coverage "
                                          f"WHERE symbol=? AND {_OWN}", (symbol, profile_id)):
                coverage[row["kind"]].append((row["source"], row["start_date"], row["end_date"]))
            # A later split changes Schwab's older candles, so splits must be known up to yesterday, whatever the end is.
            split_end = max(end, shift(today, -1)) if price_basis == "split_adjusted" else end
            verify_cash = cash_wanted is None or symbol in cash_wanted
            for kind, last in ((DISTRIBUTION, end), (SPLIT, split_end)):
                if kind == DISTRIBUTION and not verify_cash:
                    continue
                for lo, hi in _gaps([entry[1:] for entry in coverage[kind]], start, last):
                    errors.append(f"{symbol}: no verified {kind} record for {lo} to {hi}.")
            splits = _choose(rows, coverage, SPLIT, start, max(split_end, today) if price_basis == "split_adjusted" else end,
                             errors, warnings, symbol)
            # A split that no session applies would change the amounts here and never reach an as-traded replay.
            errors += [f"{symbol} {day}: the listed split date is not a trading day." for day in splits
                       if not session_bounds(date.fromisoformat(day))]
            splits = {day: row for day, row in splits.items()
                      if day <= max(today, end) and session_bounds(date.fromisoformat(day))}
            paid = _choose(rows, coverage, DISTRIBUTION, start, end, errors, warnings, symbol) if verify_cash else {}
            for day, row in [*splits.items(), *paid.items()]:
                if row["note"]:
                    errors.append(f"{symbol} {day}: {row['note']}")
            for day in splits:
                for stored in INTERVALS[interval] if bars and start < day <= today else ():
                    if _saved_before(connection, symbol, stored, start, min(day, shift(end, 1)), day):
                        errors.append(f"{symbol}: {stored} bars from before the split of {day} were saved on the old share "
                                      "basis. Load them again.")
            for day, row in paid.items():
                if row["currency"] != "USD":
                    errors.append(f"{symbol} {day}: the distribution is not in US dollars.")
                    continue
                if not session_bounds(date.fromisoformat(day)):
                    errors.append(f"{symbol} {day}: the listed ex-date is not a trading day.")
                    continue
                later = [split for split in splits if day < split <= today]
                if day in splits:
                    errors.append(f"{symbol} {day}: a split and a distribution share this ex-date, so the amount's share "
                                  "basis is not known.")
                if row["basis"] != "as_paid" and later:
                    errors.append(f"{symbol} {day}: {row['source']} does not say whether this amount is from before the "
                                  "later split.")
                cash = row["cash"]
                if price_basis == "split_adjusted":
                    for split in later:
                        cash /= _split_factor(splits[split])
                events.setdefault(day, {})[symbol] = {"cash": round(cash, 10), "pay_date": row["pay_date"], "split": 1.0}
            if price_basis == "as_traded":
                for day, row in splits.items():
                    entry = events.setdefault(day, {}).setdefault(symbol, {"cash": 0.0, "pay_date": None, "split": 1.0})
                    entry["split"] = _split_factor(row)
    return {"events": dict(sorted(events.items())), "errors": list(dict.fromkeys(errors)),
            "warnings": list(dict.fromkeys(warnings))}


def list_events(db_path, symbol: str, *, profile_id: str | None = None, history=False, limit=500) -> list[dict]:
    """Stored rows of one symbol, newest ex-date first, with their source: the shared ones and this profile's imports.
    ``history`` adds corrected rows."""
    with _reader(db_path) as connection:
        return [dict(row) for row in connection.execute(
            f"""SELECT e.symbol, e.kind, e.ex_date, e.source, {', '.join('e.' + name for name in _FIELDS)},
                       e.first_seen_at, e.superseded_at, f.origin, f.published_at
                FROM (SELECT * FROM corp_action_events WHERE symbol=? AND {_OWN}) e
                JOIN corp_action_fetches f ON f.id=e.fetch_id {'' if history else 'WHERE e.superseded_at IS NULL'}
                ORDER BY e.ex_date DESC, e.id DESC LIMIT ?""", (symbol.strip().upper(), profile_id, limit))]


def coverage_report(db_path, profile_id: str, symbols, start_date: str, end_date: str, *, interval="1d", now=None) -> dict:
    """Coverage, gaps, the latest answer of each source and this profile's own imports, for the interface."""
    loaded = load_actions(db_path, symbols, start_date, end_date, profile_id=profile_id, interval=interval, now=now)
    names = list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    marks = ",".join("?" * len(names))
    with _reader(db_path) as connection:
        ranges = [dict(row) for row in connection.execute(
            f"""SELECT symbol, kind, source, start_date, end_date, entitlement, verified_at FROM corp_action_coverage
                WHERE symbol IN ({marks}) AND {_OWN} ORDER BY symbol, kind, source, start_date""", (*names, profile_id))]
        latest = [dict(row) for source in ("issuer", "webull", "massive") for row in connection.execute(
            "SELECT source, dataset, started_at, status, detail, published_at FROM corp_action_fetches "
            "WHERE source=? ORDER BY started_at DESC LIMIT 5", (source,))]
        imports = [dict(row) for row in connection.execute(
            """SELECT id batch_id, origin, started_at imported_at, status, added, corrected, withdrawn FROM corp_action_fetches
               WHERE source='csv' AND dataset='csv' AND profile_id=? ORDER BY started_at DESC LIMIT 50""", (profile_id,))]
    night = massive_night(_utc(now))
    return {"ready": not loaded["errors"], "errors": loaded["errors"], "warnings": loaded["warnings"],
            "events": sum(len(entry) for entry in loaded["events"].values()), "coverage": ranges, "latest": latest,
            "imports": imports, "massive": _budget(db_path, night) if night else None, "csv_columns": list(CSV_COLUMNS)}


# --------------------------------------------------------------------------- the backend task

def enabled() -> bool:
    """Off with BULLWARD_CORPORATE_ACTIONS=0, and wherever market polling is off (tests, isolated services)."""
    off = ("0", "false", "no", "off")
    return setting(ENABLE_NAME).lower() not in off and setting("INVEST_LIVE_FEED").lower() not in off


async def run(db_path, *, startup_seconds=STARTUP_SECONDS, idle_seconds=IDLE_SECONDS, soon_seconds=SOON_SECONDS) -> None:
    """Lifespan task: fills the store at the first start and keeps it current. Failures are logged by type only."""
    if not enabled():
        return
    await asyncio.sleep(startup_seconds)
    while True:
        waiting = False
        for job in (sync_issuer, sync_webull, sync_massive):
            try:
                result = await job(db_path)
            except Exception as error:
                log.warning("Corporate actions: %s failed (%s).", job.__name__, type(error).__name__)
                continue
            waiting = waiting or (job is sync_massive and result in ("ok", "partial", "error", "news_first"))
        await asyncio.sleep(soon_seconds if waiting else idle_seconds)
