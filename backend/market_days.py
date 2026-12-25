"""The notice of a day on which the stock market is closed or closes early, for today and the next weekday, and the next
two regular sessions for the countdown to the open or the close.

Two sources. The calendar package knows the scheduled holidays and early closes of every year, with their names. Schwab's
market hours are asked too, at most once an hour while a page is open, because a closure can be announced at short notice
(a day of mourning, a storm) and the package learns that only with an update. The one that says less trading counts, so an
answer from Schwab never hides a holiday. Display only: automation keeps to ``timeframes``.
"""

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
import logging
from time import monotonic

from . import schwab
from .timeframes import EASTERN, _calendar_for_year, session_bounds

log = logging.getLogger(__name__)
USUAL_CLOSE = time(16)
AGAIN, AGAIN_AFTER_FAILURE = 3600, 600      # seconds until Schwab is asked about the same day again
_reports: dict[date, tuple[float, dict | None]] = {}        # day -> (when to ask again, what Schwab said last)


def _name(calendar, day):
    """The calendar's name of a holiday or early close, or None."""
    for rules in (calendar.regular_holidays, *(rules for _close, rules in calendar.special_closes)):
        names = rules.holidays(day.isoformat(), day.isoformat(), return_name=True) if hasattr(rules, "holidays") else ()
        if len(names):
            return str(names.iloc[0])
    return None


@lru_cache(maxsize=64)      # finding a name takes up to 50 ms, and every open page asks once a minute
def scheduled(day):
    """{closed, close, reason} of a weekday by the calendar package. Read it, never change it."""
    calendar, bounds = _calendar_for_year(day.year), session_bounds(day)
    if calendar is None:
        return {"closed": False, "close": None, "reason": None}
    close = bounds[1].astimezone(EASTERN).time() if bounds else None
    early = close is not None and close < USUAL_CLOSE
    return {"closed": bounds is None, "close": close if early else None,
            "reason": _name(calendar, day) if early or bounds is None else None}


def read_hours(body, day):
    """{closed, close} from Schwab's market hours, or None when the answer does not clearly say it for this day."""
    products = body.get("equity") if isinstance(body, dict) else None
    rows = [row for row in products.values() if isinstance(row, dict)] if isinstance(products, dict) else []
    if len(rows) != 1 or str(rows[0].get("date"))[:10] != day.isoformat():
        return None
    hours = rows[0].get("sessionHours")
    regular = hours.get("regularMarket") if isinstance(hours, dict) else None
    if rows[0].get("isOpen") is False and not regular:
        return {"closed": True, "close": None}
    try:
        end = datetime.fromisoformat(regular[-1]["end"])
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    if end.tzinfo is None:
        return None
    end = end.astimezone(EASTERN)
    if rows[0].get("isOpen") is not True or end.date() != day or end.time() <= time(9, 30):
        return None
    return {"closed": False, "close": end.time() if end.time() < USUAL_CLOSE else None}


async def ask(day, client=None):
    """Schwab's word on this day, from memory when it is recent. Never raises: without an answer the calendar decides."""
    due, found = _reports.get(day, (0, None))
    if monotonic() < due:
        return found
    client = client or schwab.get_client()
    if client.state() not in ("ok", "expiring"):
        return found
    for old in [old for old in _reports if old < day - timedelta(days=7)]:
        del _reports[old]
    _reports[day] = (monotonic() + AGAIN_AFTER_FAILURE, found)      # first, so that two pages do not ask twice
    try:
        found = read_hours(await client.market_hours(day), day)
    except Exception as error:      # whatever goes wrong there, the calendar's notice must still appear
        log.info("Schwab market hours are not available (%s).", type(error).__name__)
        return found
    if found:
        _reports[day] = (monotonic() + AGAIN, found)
    return found


def _both(day, reported):
    """The calendar and Schwab together: the one with less trading counts."""
    known = scheduled(day)
    if not reported or known["closed"]:
        return known
    if reported["closed"]:
        return {"closed": True, "close": None, "reason": "reported by Schwab, not a scheduled holiday"}
    if reported["close"] and (known["close"] is None or reported["close"] < known["close"]):
        return {"closed": False, "close": reported["close"], "reason": known["reason"] or "reported by Schwab"}
    return known


def _weekday(day):
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _long(day):
    return f"{day:%a, %b} {day.day}"


def _clock(at):
    return f"{at.hour % 12 or 12}:{at:%M %p} ET"


def notices(now, reports=None):
    """[{day, kind, text}] for today and the next weekday; empty when both are usual."""
    local, reports, out = now.astimezone(EASTERN), reports or {}, []
    today = local.date()
    following = _weekday(today + timedelta(days=1))
    for day in dict.fromkeys((today, following)):
        if day.weekday() >= 5:
            continue
        found = _both(day, reports.get(day))
        reason = f" ({found['reason']})" if found["reason"] else ""
        when = "today" if day == today else "tomorrow, " + _long(day) if day == today + timedelta(days=1) else "on " + _long(day)
        if found["closed"]:
            after = _weekday(day + timedelta(days=1))
            while _both(after, reports.get(after))["closed"]:
                after = _weekday(after + timedelta(days=1))
            text = f"Market is closed {when}{reason}. Opens again {_long(after)}, 9:30 AM ET."
        elif found["close"]:
            over = day == today and local.time() >= found["close"]
            comma = "" if day == today else ","
            text = f"Market {'closed' if over else 'closes'} early {when}{comma} at {_clock(found['close'])}{reason}."
        else:
            continue
        out.append({"day": day.isoformat(), "kind": "closed" if found["closed"] else "early", "text": text})
    return out


def sessions(now, reports=None):
    """[open, close] in epoch milliseconds of the regular session that runs now or comes next, and of the one after it."""
    reports, out = reports or {}, []
    today = now.astimezone(EASTERN).date()
    for day in (today + timedelta(days=ahead) for ahead in range(15)):
        bounds = session_bounds(day)
        if not bounds or (found := _both(day, reports.get(day)))["closed"]:
            continue
        end = datetime.combine(day, found["close"], EASTERN) if found["close"] else bounds[1]
        if now < end:
            out.append([int(moment.timestamp() * 1000) for moment in (bounds[0], end)])
        if len(out) == 2:
            break
    return out


async def current(clock=None):
    now = clock or datetime.now(UTC)
    today = now.astimezone(EASTERN).date()
    days = [day for day in (today, _weekday(today + timedelta(days=1))) if day.weekday() < 5]
    reports = dict(zip(days, await asyncio.gather(*map(ask, days))))
    said = {day.isoformat(): found and ("closed" if found["closed"] else str(found["close"] or "usual"))
            for day, found in reports.items()}
    return {"notices": notices(now, reports), "schwab": said, "sessions": sessions(now, reports),
            "now": int((clock or datetime.now(UTC)).timestamp() * 1000)}      # read now: asking Schwab can take seconds
