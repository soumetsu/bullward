"""Aggregate regular-session Nasdaq stock candles from UTC minute candles."""

from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars

from .candles import CandleMinute

INTERVAL_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "1d": 390}
EASTERN = ZoneInfo("America/New_York")


@lru_cache(maxsize=32)
def _calendar_for_year(year):
    try:
        return exchange_calendars.get_calendar(
            "XNAS", start=f"{year:04d}-01-01", end=f"{year:04d}-12-31"
        )
    except (TypeError, ValueError, OverflowError):
        return None


@lru_cache(maxsize=2048)
def session_bounds(day):
    calendar = _calendar_for_year(day.year)
    if calendar is None:
        return None
    try:
        if not calendar.is_session(day):
            return None
        start = calendar.session_open(day).to_pydatetime().astimezone(UTC)
        end = calendar.session_close(day).to_pydatetime().astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None
    return start, end


def trading_bounds(minute, session="RTH"):
    local = minute.astimezone(EASTERN)
    day = local.date()
    if session == "OVN" and local.hour >= 20:
        day += timedelta(days=1)
    regular = session_bounds(day)
    if not regular or session == "RTH":
        return regular
    def at(date, hour):
        return datetime.combine(date, time(hour), EASTERN).astimezone(UTC)
    if session == "PRE":
        return at(day, 4), regular[0]
    if session == "ATH":
        return regular[1], at(day, 20)
    if session == "OVN":
        return at(day - timedelta(days=1), 20), at(day, 4)
    return None


def aggregate_candles(minutes: list[CandleMinute], interval: str, as_of: datetime) -> list[dict]:
    duration = timedelta(minutes=INTERVAL_MINUTES[interval])
    one_minute = timedelta(minutes=1)
    buckets = {}
    for row in minutes:
        candle = row["candle"]
        minute = datetime.fromisoformat(candle["timestamp"])
        session = trading_bounds(minute, row.get("session", "RTH"))
        if session is None or not session[0] <= minute < session[1] or minute > as_of:
            continue
        opened, closed = session
        start = opened if interval == "1d" else opened + ((minute - opened) // duration) * duration
        end = closed if interval == "1d" else min(start + duration, closed)
        buckets.setdefault((start, end), {})[minute] = candle

    result = []
    for (start, end), minute_candles in sorted(buckets.items()):
        candles = [minute_candles[minute] for minute in sorted(minute_candles)]
        volumes = [candle["volume"] for candle in candles]
        result.append({
            "candle": {
                "timestamp": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "open": candles[0]["open"],
                "high": max(candle["high"] for candle in candles),
                "low": min(candle["low"] for candle in candles),
                "close": candles[-1]["close"],
                "volume": None if None in volumes else sum(volumes),
            },
            "ended": as_of >= end,
            "observed_minutes": len(candles),
            "expected_minutes": (end - start) // one_minute,
        })
    return result
