"""Scheduled-event calendar: official FOMC announcement days, known earnings days and the entry blackout rule.

Pure Python, no network and no model. ``blackout_status`` counts XNYS trading days (exchange_calendars), never calendar
days, and says what it does not know: a stock without an earnings schedule that covers the window is
``calendar_unavailable``, not ``verified_clear``.

Earnings dates come from the caller (``earnings_dates``) or from one JSON file: the path in BULLWARD_EARNINGS_CALENDAR,
else ``<database>.earnings-calendar.json`` beside the database. Per symbol the file holds either a list of dates or
``{"dates": [...], "covered_from": "YYYY-MM-DD", "covered_through": "YYYY-MM-DD"}``. A plain list has no declared
coverage; it covers a window only when the next listed report is at most MAX_REPORT_GAP_DAYS away, because a longer gap
means that a quarterly report is missing from the list.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import tempfile

import exchange_calendars

from .settings import setting
from .timeframes import EASTERN

log = logging.getLogger(__name__)

EARNINGS_ENV = "BULLWARD_EARNINGS_CALENDAR"
STORE_SUFFIX = ".earnings-calendar.json"
WINDOW_TRADING_DAYS = 2
MAX_REPORT_GAP_DAYS = 130
STATUSES = ("blocked_fomc", "blocked_earnings", "verified_clear", "calendar_unavailable")

# Decision days (second meeting day) of the scheduled meetings, from federalreserve.gov/monetarypolicy/fomccalendars.htm
# and fomchistorical2020.htm, read on 2026-12-27. Left out: the unscheduled 2020 meetings (March 3 and 15), the meeting
# of March 17-18, 2020 (cancelled on March 15) and October 26-27, 2027, which has no policy announcement (Federal Reserve
# release of 2026-11-12, which also replaced the December 2027 meeting with November 16-17).
FOMC_DATES = tuple(date.fromisoformat(day) for day in (
    "2020-01-29", "2020-04-29", "2020-06-10", "2020-07-29", "2020-09-16", "2020-11-05", "2020-12-16",
    "2021-01-27", "2021-03-17", "2021-04-28", "2021-06-16", "2021-07-28", "2021-09-22", "2021-11-03", "2021-12-15",
    "2022-01-26", "2022-03-16", "2022-05-04", "2022-06-15", "2022-07-27", "2022-09-21", "2022-11-02", "2022-12-14",
    "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14", "2023-07-26", "2023-09-20", "2023-11-01", "2023-12-13",
    "2024-01-31", "2024-03-20", "2024-05-01", "2024-06-12", "2024-07-31", "2024-09-18", "2024-11-07", "2024-12-18",
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17", "2028-01-26",
))
FOMC_COVERAGE = (date(2020, 1, 1), FOMC_DATES[-1])

KNOWN_ETFS = frozenset((
    "SPY", "QQQ", "IWM", "DIA", "VOO", "VTI", "VXUS", "VXF", "IUSG", "IUSV",                      # broad market
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC", "SMH", "IGV",   # sectors
    "SGOV", "SHY", "BIL", "IEF", "TLT", "BND", "AGG",                                             # bills and bonds
    "GLD", "GLDM", "IAU", "SLV", "SIVR", "GDX", "USO", "IBIT",                                    # commodities, crypto
))


@dataclass(frozen=True)
class EarningsSchedule:
    dates: tuple[date, ...]
    covered_from: date | None = None
    covered_through: date | None = None

    def covers(self, start: date, end: date) -> bool:
        """Whether an absent report between ``start`` and ``end`` means that none is scheduled."""
        if self.covered_from is not None and self.covered_through is not None:
            return self.covered_from <= start and end <= self.covered_through
        upcoming = next((day for day in self.dates if day >= start), None)
        return upcoming is not None and upcoming >= end and (upcoming - start).days <= MAX_REPORT_GAP_DAYS


# --------------------------------------------------------------------------- trading days

@lru_cache(maxsize=1)
def _sessions() -> tuple[date, ...]:
    calendar = exchange_calendars.get_calendar("XNYS", start="2019-12-01", end="2028-12-31")
    return tuple(session.date() for session in calendar.sessions)


def _session_index(day: date) -> int | None:
    """Position of the first XNYS session on or after ``day``, or None outside the calendar."""
    sessions = _sessions()
    index = bisect_left(sessions, day)
    return index if day >= sessions[0] and index < len(sessions) else None


def trading_days_until(start: date, event: date) -> int | None:
    """Trading days from ``start`` to ``event``. A day without a session counts as the next session."""
    first, last = _session_index(start), _session_index(event)
    return None if first is None or last is None else last - first


# --------------------------------------------------------------------------- earnings schedules

def _schedule(entry) -> EarningsSchedule:
    """Raises ValueError, TypeError or KeyError for a malformed entry."""
    if isinstance(entry, EarningsSchedule):
        return entry
    if isinstance(entry, dict):
        bounds = [entry.get(key) for key in ("covered_from", "covered_through")]
        if (bounds[0] is None) != (bounds[1] is None):
            raise ValueError("covered_from and covered_through belong together.")
        start, end = (None if day is None else date.fromisoformat(day) for day in bounds)
        if start is not None and end < start:
            raise ValueError("covered_through precedes covered_from.")
        return EarningsSchedule(_dates(entry["dates"]), start, end)
    return EarningsSchedule(_dates(entry))


def _dates(values) -> tuple[date, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("Earnings dates must be a list of YYYY-MM-DD.")
    return tuple(sorted({date.fromisoformat(value) for value in values}))


def store_path(db_path=None) -> Path | None:
    configured = setting(EARNINGS_ENV)
    if configured:
        return Path(configured)
    return None if db_path is None else Path(f"{db_path}{STORE_SUFFIX}")


@lru_cache(maxsize=8)
def _parsed(path: str, _modified_ns: int, _size: int) -> dict[str, EarningsSchedule]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("The file must hold one object keyed by symbol.")
        return {str(symbol).strip().upper(): _schedule(entry) for symbol, entry in data.items()}
    except (OSError, ValueError, TypeError, KeyError) as error:
        log.warning("The earnings calendar %s is unreadable (%s); earnings stay unverified.", Path(path).name, error)
        return {}


def load_earnings(path) -> dict[str, EarningsSchedule]:
    """Every schedule in a calendar file. A missing or malformed file has none, so its symbols stay unverified."""
    try:
        info = os.stat(path)
    except OSError:
        return {}
    return _parsed(str(path), info.st_mtime_ns, info.st_size)


def save_earnings(path, symbol: str, dates, *, covered_from: str | None = None,
                  covered_through: str | None = None) -> None:
    """Replace one symbol's schedule and keep the others. Refuses to overwrite a file it cannot read."""
    path, symbol = Path(path), str(symbol).strip().upper()
    if not symbol:
        raise ValueError("A symbol is required.")
    entry = {"dates": [day.isoformat() for day in _dates(list(dates))]}
    if covered_from is not None or covered_through is not None:
        entry.update(covered_from=covered_from, covered_through=covered_through)
    _schedule(entry)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError("The earnings calendar file must hold one object keyed by symbol.")
    data[symbol] = entry
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            json.dump(data, output, indent=1, sort_keys=True)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _earnings_for(symbol, db_path, earnings_dates) -> EarningsSchedule | None:
    if earnings_dates is not None:
        entry = next((value for key, value in earnings_dates.items() if str(key).strip().upper() == symbol), None)
        return None if entry is None else _schedule(entry)
    path = store_path(db_path)
    return None if path is None else load_earnings(path).get(symbol)


# --------------------------------------------------------------------------- blackout

def _status(status, reason=None, kind=None, event=None, away=None) -> dict:
    return {"blocked": status.startswith("blocked_"), "status": status, "reason": reason, "event_kind": kind,
            "event_date": event and event.isoformat(), "trading_days_away": away}


def _next_event(dates, day: date) -> tuple[date, int] | None:
    index = bisect_left(dates, day)
    away = trading_days_until(day, dates[index]) if index < len(dates) else None
    return None if away is None else (dates[index], away)


def blackout_status(symbol: str, as_of: datetime, *, db_path=None, window_trading_days: int = WINDOW_TRADING_DAYS,
                    earnings_dates: dict[str, list[str]] | None = None, is_etf: bool | None = None) -> dict:
    """Whether a new entry in ``symbol`` is blocked by an FOMC or earnings day 0 to ``window_trading_days`` trading days
    after the US/Eastern date of ``as_of``. Funds have no blackout. A blocked FOMC day is reported before earnings.

    ``calendar_unavailable`` does not block by itself: ``blocked`` stays False and the caller decides."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must include a timezone.")
    if isinstance(window_trading_days, bool) or not isinstance(window_trading_days, int) or window_trading_days < 0:
        raise ValueError("window_trading_days must be a whole number of at least 0.")
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        raise ValueError("A symbol is required.")
    if symbol in KNOWN_ETFS if is_etf is None else is_etf:
        return _status("verified_clear", "Funds have no single-stock event blackout.")
    day = as_of.astimezone(EASTERN).date()
    first = _session_index(day)
    if first is None or first + window_trading_days >= len(_sessions()):
        return _status("calendar_unavailable", f"{day} is outside the trading calendar.")
    window_end = _sessions()[first + window_trading_days]
    schedule = _earnings_for(symbol, db_path, earnings_dates)
    for kind, label, dates in (("fomc", "FOMC decision", FOMC_DATES),
                               ("earnings", f"{symbol} earnings", schedule.dates if schedule else ())):
        found = _next_event(dates, day)
        if found and found[1] <= window_trading_days:
            event, away = found
            when = "today" if away == 0 else f"in {away} trading day{'s' if away > 1 else ''}"
            return _status(f"blocked_{kind}", f"{label} {when} ({event}).", kind, event, away)
    if not (FOMC_COVERAGE[0] <= day and window_end <= FOMC_COVERAGE[1]):
        return _status("calendar_unavailable", f"The FOMC schedule does not cover {day} to {window_end}.")
    if schedule is None or not schedule.covers(day, window_end):
        return _status("calendar_unavailable", f"No earnings schedule for {symbol} covers {day} to {window_end}.")
    return _status("verified_clear")
