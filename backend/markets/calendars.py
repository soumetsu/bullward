"""Asset-class market calendars built strictly on ``exchange_calendars`` (Prompt 100).

No hardcoded single-year holiday calendars: uses ``exchange_calendars`` ``24/7``, ``24/5``,
``us_futures`` (CME Globex), and ``XNAS`` (US equities/ETFs).
"""

from __future__ import annotations

from datetime import UTC, datetime, time as dtime, timedelta
from functools import lru_cache
from typing import Any

import exchange_calendars

from ..timeframes import EASTERN

CALENDAR_BY_ASSET = {
    "crypto": "24/7",
    "events": "24/7",
    "futures": "us_futures",
    "forex": "24/5",
    "fixed_income": "XNAS",
}


@lru_cache(maxsize=16)
def _calendar(name: str, year: int):
    try:
        return exchange_calendars.get_calendar(name, start=f"{year - 1:04d}-01-01", end=f"{year + 1:04d}-12-31")
    except Exception:
        return None


def cme_maintenance_window(now: datetime) -> bool:
    """CME Globex daily maintenance halt: 17:00–18:00 ET Mon–Thu (plus weekend Fri 17:00–Sun 18:00 ET)."""
    et = now.astimezone(EASTERN)
    wd = et.weekday()  # Mon=0 .. Sun=6
    t = et.time()
    if wd == 5:  # Saturday: closed all day
        return True
    if wd == 4 and t >= dtime(17, 0):  # Friday after 17:00 ET
        return True
    if wd == 6 and t < dtime(18, 0):  # Sunday before 18:00 ET
        return True
    return dtime(17, 0) <= t < dtime(18, 0)


def cme_entry_blackout(now: datetime) -> bool:
    """Avoid new futures entries within 10 minutes of the 17:00 ET maintenance halt or first 5 min after reopen."""
    et = now.astimezone(EASTERN)
    if cme_maintenance_window(now):
        return True
    t = et.time()
    return dtime(16, 50) <= t < dtime(17, 0) or dtime(18, 0) <= t < dtime(18, 5)


def fx_active_sessions(now: datetime) -> list[str]:
    """Active major Spot FX liquidity centers (UTC hour windows)."""
    utc_h = now.astimezone(UTC).hour
    if fx_weekend_closed(now):
        return []
    active = []
    if utc_h >= 22 or utc_h < 7:
        active.append("Sydney")
    if 0 <= utc_h < 9:
        active.append("Tokyo")
    if 7 <= utc_h < 16:
        active.append("London")
    if 12 <= utc_h < 21:
        active.append("New York")
    return active


def fx_weekend_closed(now: datetime) -> bool:
    """Retail/interbank Spot FX closes Friday 17:00 ET and reopens Sunday 17:00 ET."""
    et = now.astimezone(EASTERN)
    wd = et.weekday()
    t = et.time()
    if wd == 5:
        return True
    if wd == 4 and t >= dtime(17, 0):
        return True
    if wd == 6 and t < dtime(17, 0):
        return True
    return False


def market_status(asset_class: str, now: datetime | None = None) -> dict[str, Any]:
    """Current open/closed status, calendar id, and human-friendly session label for ``asset_class``."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cal_id = CALENDAR_BY_ASSET.get(asset_class, "24/7")
    if asset_class in ("crypto", "events"):
        return {
            "asset_class": asset_class, "calendar_id": cal_id, "is_open": True,
            "session": "24/7 Continuous", "entry_allowed": True, "detail": "Trades 24 hours a day, 7 days a week.",
        }
    if asset_class == "futures":
        in_maint = cme_maintenance_window(now)
        cal = _calendar("us_futures", now.year)
        et = now.astimezone(EASTERN)
        is_hol = False
        if cal is not None and not in_maint:
            probe_day = et.date() + timedelta(days=1) if et.hour >= 18 else et.date()
            try:
                is_hol = not cal.is_session(probe_day)
            except Exception:
                is_hol = False
        is_open = not in_maint and not is_hol
        entry_ok = is_open and not cme_entry_blackout(now)
        sess = "Maintenance / Closed" if not is_open else ("RTH Cash Open" if dtime(9, 30) <= et.time() < dtime(16, 0) else "Globex Electronic")
        return {
            "asset_class": asset_class, "calendar_id": cal_id, "is_open": is_open,
            "session": sess, "entry_allowed": entry_ok,
            "detail": "CME Globex (~23/5, Sun 18:00–Fri 17:00 ET, daily halt 17:00–18:00 ET).",
        }
    if asset_class == "forex":
        closed = fx_weekend_closed(now)
        sessions = fx_active_sessions(now)
        overlap = "London + New York Overlap" if ("London" in sessions and "New York" in sessions) else (
            " · ".join(sessions) if sessions else "Weekend Closed"
        )
        et = now.astimezone(EASTERN)
        rollover_spread = (not closed) and dtime(16, 55) <= et.time() < dtime(17, 15)
        return {
            "asset_class": asset_class, "calendar_id": cal_id, "is_open": not closed,
            "session": overlap, "active_centers": sessions,
            "entry_allowed": (not closed) and (not rollover_spread),
            "detail": "24/5 interbank FX (Sun 17:00–Fri 17:00 ET). Tightest spreads during London/NY overlap.",
        }
    # fixed_income (Treasury/commodity ETFs follow NYSE/Nasdaq hours; yield curve updates daily)
    cal = _calendar("XNAS", now.year)
    et = now.astimezone(EASTERN)
    is_open = False
    if cal is not None:
        try:
            if cal.is_session(et.date()):
                o = cal.session_open(et.date()).to_pydatetime().astimezone(UTC)
                c = cal.session_close(et.date()).to_pydatetime().astimezone(UTC)
                is_open = o <= now < c
        except Exception:
            is_open = False
    return {
        "asset_class": asset_class, "calendar_id": cal_id, "is_open": is_open,
        "session": "Regular US Bond/ETF Session" if is_open else "After Hours / Closed",
        "entry_allowed": is_open,
        "detail": "Treasury/Commodity ETFs trade during NYSE/Nasdaq regular hours; FRED/Treasury yields update daily.",
    }
