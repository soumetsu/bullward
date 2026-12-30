"""A synthetic option market for the Prompt 101 tests: Black-Scholes mids, real-looking spreads, exact timestamps."""
from datetime import UTC, date, datetime, timedelta

from backend import database, option_history as oh
from backend.paper import transaction
from backend.schwab import to_schwab_symbol
from backend.sim_lab import bs_option_price
from backend.timeframes import EASTERN
from backend.workspace import DEFAULT_PROFILE_ID as PROFILE   # noqa: F401 - shared with the tests

DAY = date(2026, 12, 16)            # a Wednesday with a full session
EXPIRY = date(2027, 1, 29)          # 44 days later
OTHER = "00000000-0000-4000-8000-0000000000aa"


def et(hour, minute=0, second=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=EASTERN).astimezone(UTC)


def ms(moment):
    return int(moment.timestamp() * 1000)


def code(underlying, kind, strike, expiry=EXPIRY):
    return f"{underlying}{expiry:%y%m%d}{kind[0]}{round(strike * 1000):08d}"


def quote(underlying, kind, strike, spot, at, *, expiry=EXPIRY, vol=0.3, spread=0.10, **changes):
    price, delta, theta = bs_option_price(spot, strike, (expiry - at.astimezone(EASTERN).date()).days / 365, vol, kind=kind)
    price = round(price, 2)
    return {"symbol": code(underlying, kind, strike, expiry), "underlying": underlying, "expiry": expiry.isoformat(), "kind": kind, "strike": strike,
            "bid": round(max(0, price - spread / 2), 2), "ask": round(price + spread / 2, 2), "bid_size": 50, "ask_size": 50, "last": price,
            "volume": 2000, "open_interest": 5000, "imp_vol": vol, "delta": delta, "gamma": 0.02, "theta": theta, "vega": 0.1,
            "quote_time_ms": ms(at) - 500, "recv_ts_ms": ms(at), **changes}


def chain(underlying, spot, at, *, strikes=None, expiry=EXPIRY, **changes):
    strikes = strikes or [round(spot * (0.86 + 0.02 * n)) for n in range(15)]
    return [quote(underlying, kind, strike, spot, at, expiry=expiry, **changes) for kind in ("CALL", "PUT") for strike in dict.fromkeys(strikes)]


def database_at(tmp_path):
    path = tmp_path / "options.sqlite3"
    database.migrate_database(path)
    return path


def store(db, at, underlying, spot, rows, dataset=oh.SCHWAB):
    """One snapshot captured at ``at``."""
    slot = oh.slot_at(at)
    with transaction(db) as connection:
        snapshot = oh._insert_snapshot(connection, dataset, dict(
            underlying=underlying, slot_ms=ms(slot[0]), captured_ms=ms(at), spot=spot, spot_bid=spot - 0.01, spot_ask=spot + 0.01, spot_time_ms=ms(at) - 300))
        assert snapshot is not None
        oh._add_quotes(connection, dataset, snapshot, rows, {})


def daily_bars(db, symbol, closes, last=DAY):
    """Cached daily candles whose newest one is ``last``; closes are oldest first."""
    days = oh.sessions_between(last - timedelta(days=int(len(closes) * 1.6) + 15), last)[-len(closes):]
    with transaction(db) as connection:
        for day, close in zip(days, closes, strict=True):
            start = ms(datetime(day.year, day.month, day.day, tzinfo=EASTERN))
            connection.execute("""INSERT OR REPLACE INTO history_bars (symbol, interval, ts_ms, source, open, high, low, close, volume, session, fetched_at_ms)
                                  VALUES (?, '1d', ?, 'schwab', ?, ?, ?, ?, 1000000, 'regular', 1)""", (symbol, start, close, close + 1, close - 1, close))
    return days


def raw_option(q, **changes):
    """A contract as Schwab's chain endpoint sends it."""
    return {"symbol": to_schwab_symbol(q["symbol"]), "bid": q["bid"], "ask": q["ask"], "last": q["last"], "mark": q["last"], "bidSize": q["bid_size"],
            "askSize": q["ask_size"], "totalVolume": q["volume"], "openInterest": q["open_interest"], "volatility": q["imp_vol"] * 100,
            "delta": q["delta"], "gamma": q["gamma"], "theta": q["theta"], "vega": q["vega"], "multiplier": 100.0, "isDelayed": False,
            "quoteTimeInLong": q["quote_time_ms"], "tradeTimeInLong": q["quote_time_ms"], **changes}


def raw_chain(underlying, spot, at, rows, **changes):
    body = {"symbol": underlying, "status": "SUCCESS", "isDelayed": False, "underlyingPrice": spot, "callExpDateMap": {}, "putExpDateMap": {},
            "underlying": {"last": spot, "mark": spot, "bid": spot - 0.01, "ask": spot + 0.01, "quoteTime": ms(at) - 300, "delayed": False}}
    for q in rows:
        side = body["callExpDateMap" if q["kind"] == "CALL" else "putExpDateMap"]
        side.setdefault(f"{q['expiry']}:44", {}).setdefault(str(q["strike"]), []).append(raw_option(q))
    return {**body, **changes}
