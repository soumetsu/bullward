"""Trading horizons for Wave 7 strategy research: scalp, intraday and swing.

Each horizon fixes the bar intervals it trades, how far back to look (sized to the measured
provider depth in backend/history.py), the walk-forward fold sizes, rough trades-per-year
expectations, annualization, session handling and the default order latency.

    scalp     1m and 5m bars, holds of minutes, flat by the session close.
    intraday  15m and 1h bars, flat by the session close.
    swing     1d bars, multi-day holds; positions may stay open overnight and a stop or signal
              crossed by an overnight gap fills at the next session's open (never at the stop).

Measured history depth (backend/history.py docstring): Schwab 1m about 48 calendar days, 5m/15m/30m
about 260 days, no native hourly, 1d back to 1985. Massive about 2 years of every interval, no
same-day intraday. Default lookbacks below stay inside the Schwab depth (with margin) so the
'auto' source normally answers from Schwab; a longer --lookback falls back to Massive.

Hourly bars are built here from 30-minute bars aligned to the 09:30 ET open (09:30-10:30, ...,
15:30-16:00), not from history.py's clock-aligned 1h buckets, which straddle the open.

Bar loading (``load_bars``) reads the local cache only unless ``fetch=True``; with ``fetch=True``
it goes through history.get_history (Schwab first, Massive fallback). Nothing here calls a model.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time as dtime, timedelta

from .backtest import DAILY_MINUTES, HORIZON_EXEC_DELAY_MS, periods_per_year
from .timeframes import EASTERN, session_bounds

UNIVERSE = ("SPY", "QQQ", "AAPL", "NVDA", "TSLA", "MSFT")
INTERVAL_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "1d": DAILY_MINUTES}
# Which cached history interval each backtest interval is read from (1h is rebuilt from 30m).
SOURCE_INTERVAL = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "30m", "1d": "1d"}
MAX_BARS = 60_000          # cap per (symbol, interval) series; the most recent bars are kept
MAX_FOLDS = 12             # most recent folds kept per series


@dataclass(frozen=True)
class FoldSpec:
    train_sessions: int
    test_sessions: int

    @property
    def step_sessions(self) -> int:
        return self.test_sessions


@dataclass(frozen=True)
class Horizon:
    name: str
    label: str
    intervals: tuple[str, ...]
    lookback_days: dict = field(default_factory=dict)     # interval -> calendar days
    folds: dict = field(default_factory=dict)             # interval -> FoldSpec
    trades_per_year: tuple[int, int] = (0, 0)              # rough plausible range per symbol
    flat_by_close: bool = True
    hold_overnight: bool = False
    exec_delay_ms: int = 1000
    max_hold_bars: dict = field(default_factory=dict)     # interval -> safety time exit (bars)
    description: str = ""

    def interval_minutes(self, interval: str) -> int:
        return INTERVAL_MINUTES[interval]

    def periods_per_year(self, interval: str) -> int:
        return periods_per_year(INTERVAL_MINUTES[interval])

    def to_dict(self) -> dict:
        data = asdict(self)
        data["intervals"] = list(self.intervals)
        data["folds"] = {key: {"train_sessions": spec.train_sessions, "test_sessions": spec.test_sessions}
                         for key, spec in self.folds.items()}
        data["trades_per_year"] = list(self.trades_per_year)
        data["periods_per_year"] = {interval: self.periods_per_year(interval) for interval in self.intervals}
        return data


HORIZONS: dict[str, Horizon] = {
    "scalp": Horizon(
        name="scalp", label="Scalp", intervals=("1m", "5m"),
        lookback_days={"1m": 45, "5m": 255},
        folds={"1m": FoldSpec(10, 5), "5m": FoldSpec(20, 10)},
        trades_per_year=(500, 10_000), flat_by_close=True, hold_overnight=False,
        exec_delay_ms=HORIZON_EXEC_DELAY_MS["scalp"], max_hold_bars={"1m": 60, "5m": 24},
        description="Holds of minutes on 1m/5m bars; flat by the session close."),
    "intraday": Horizon(
        name="intraday", label="Intraday", intervals=("15m", "1h"),
        lookback_days={"15m": 255, "1h": 255},
        folds={"15m": FoldSpec(40, 20), "1h": FoldSpec(60, 20)},
        trades_per_year=(100, 1_500), flat_by_close=True, hold_overnight=False,
        exec_delay_ms=HORIZON_EXEC_DELAY_MS["intraday"], max_hold_bars={"15m": 26, "1h": 7},
        description="Holds of hours on 15m/1h bars; flat by the session close."),
    "swing": Horizon(
        name="swing", label="Swing", intervals=("1d",),
        lookback_days={"1d": 3_650},
        folds={"1d": FoldSpec(504, 126)},
        trades_per_year=(5, 60), flat_by_close=False, hold_overnight=True,
        exec_delay_ms=HORIZON_EXEC_DELAY_MS["swing"], max_hold_bars={"1d": 30},
        description="Multi-day holds on daily bars; overnight gaps fill at the next open."),
}


def get_horizon(name: str) -> Horizon:
    try:
        return HORIZONS[str(name).strip().lower()]
    except KeyError:
        raise ValueError(f"Horizon must be one of {', '.join(HORIZONS)}.") from None


def horizon_catalog() -> dict:
    return {"horizons": [horizon.to_dict() for horizon in HORIZONS.values()], "universe": list(UNIVERSE)}


# --------------------------------------------------------------------------- bar conversion

def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(UTC)


def _engine_bar(timestamp: str, o, h, l, c, volume) -> dict:
    return {"timestamp": timestamp, "open": float(o), "high": float(h), "low": float(l), "close": float(c),
            "volume": volume, "bid": None, "ask": None}


def _valid(bar: dict) -> bool:
    values = [bar.get(key) for key in ("open", "high", "low", "close")]
    if any(not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in values):
        return False
    o, h, l, c = values
    return h >= l and l <= o <= h and l <= c <= h


def to_engine_bars(history_bars: list[dict], interval: str) -> list[dict]:
    """history.py bars -> backtest.simulate_bars bars (regular session only, oldest first).

    Intraday bars keep their start time and must start inside the regular session. Daily bars are
    stamped at that session's 09:30 ET open so session logic and annualization stay consistent.
    1h is rebuilt from 30m bars aligned to the open (see ``aggregate_session``)."""
    source = SOURCE_INTERVAL[interval]
    rows = sorted((b for b in history_bars if _valid(b)), key=lambda b: b["ts_ms"])
    out, seen, sessions = [], set(), {}
    for b in rows:
        if b["ts_ms"] in seen:
            continue
        seen.add(b["ts_ms"])
        moment = datetime.fromtimestamp(b["ts_ms"] / 1000, UTC)
        if source == "1d":
            day = moment.astimezone(EASTERN).date()
            bounds = _bounds(day, sessions)
            if bounds is None:
                continue
            out.append(_engine_bar(_iso(bounds[0]), b["open"], b["high"], b["low"], b["close"], b.get("volume")))
            continue
        bounds = _bounds(moment.astimezone(EASTERN).date(), sessions)
        if bounds is None or not bounds[0] <= moment < bounds[1]:
            continue
        out.append(_engine_bar(_iso(moment), b["open"], b["high"], b["low"], b["close"], b.get("volume")))
    if interval != source:
        out = aggregate_session(out, INTERVAL_MINUTES[source], INTERVAL_MINUTES[interval], sessions)
    return out


def _bounds(day: date, cache: dict):
    if day not in cache:
        cache[day] = session_bounds(day)
    return cache[day]


def aggregate_session(bars: list[dict], source_minutes: int, target_minutes: int, sessions=None) -> list[dict]:
    """Roll engine bars of ``source_minutes`` into buckets of ``target_minutes`` aligned to each session
    open. A bucket is kept only when its bars cover the whole bucket (clipped at the session close)."""
    sessions = sessions if sessions is not None else {}
    buckets: dict[str, dict] = {}
    order = []
    for bar in bars:
        opened = _parse(bar["timestamp"])
        bounds = _bounds(opened.astimezone(EASTERN).date(), sessions)
        if bounds is None:
            continue
        offset = int((opened - bounds[0]).total_seconds() // 60) // target_minutes * target_minutes
        start = bounds[0] + timedelta(minutes=offset)
        key = _iso(start)
        end = min(start + timedelta(minutes=target_minutes), bounds[1])
        item = buckets.get(key)
        if item is None:
            buckets[key] = {**bar, "timestamp": key, "_covered": source_minutes, "_need":
                            int((end - start).total_seconds() // 60)}
            order.append(key)
            continue
        item["high"], item["low"], item["close"] = max(item["high"], bar["high"]), min(item["low"], bar["low"]), bar["close"]
        item["volume"] = None if item["volume"] is None or bar["volume"] is None else item["volume"] + bar["volume"]
        item["_covered"] += source_minutes
    result = []
    for key in order:
        item = buckets[key]
        if item.pop("_covered") >= item.pop("_need"):
            result.append(item)
    return result


# --------------------------------------------------------------------------- loading

def default_window(horizon: Horizon, interval: str, *, end: datetime | None = None,
                   lookback_days: int | None = None) -> tuple[datetime, datetime]:
    """[start, end) in UTC: ``lookback_days`` (default: the horizon's) calendar days ending at ``end``
    (default: today's midnight ET, so only completed sessions are used)."""
    if end is None:
        today = datetime.now(UTC).astimezone(EASTERN).date()
        end = datetime.combine(today, dtime(0), EASTERN)
    days = lookback_days if lookback_days is not None else horizon.lookback_days[interval]
    return (end - timedelta(days=days)).astimezone(UTC), end.astimezone(UTC)


def _read_cache(db_path, symbol: str, source_interval: str, start_ms: int, end_ms: int) -> list[dict]:
    """Cached regular-session bars from ONE source: the one with the most bars in the window."""
    from . import history
    rows = history.read_bars(db_path, symbol, source_interval, start_ms, end_ms, None, False)
    by_source: dict[str, list[dict]] = {}
    for row in rows:
        by_source.setdefault(row["source"], []).append(row)
    if not by_source:
        return []
    best = max(by_source, key=lambda name: (len(by_source[name]), name == "schwab"))
    return by_source[best]


async def load_bars(symbol: str, horizon: str, interval: str | None = None, *, start=None, end=None,
                    lookback_days: int | None = None, db_path=None, fetch: bool = False,
                    source: str = "auto", max_bars: int = MAX_BARS, **history_kwargs) -> dict:
    """Bars for (symbol, horizon[, interval]) in the shape backtest.simulate_bars expects.

    fetch=False (default) reads the local history cache only: no network. fetch=True calls
    history.get_history, which fills cache gaps from Schwab/Massive. Returns
    {"symbol", "horizon", "interval", "interval_minutes", "bars", "status", "message", "source",
     "start", "end"}."""
    from . import history
    spec = get_horizon(horizon)
    interval = interval or spec.intervals[0]
    if interval not in spec.intervals:
        raise ValueError(f"{spec.name} trades {', '.join(spec.intervals)} bars, not {interval}.")
    symbol = symbol.strip().upper()
    if start is None or end is None:
        default_start, default_end = default_window(spec, interval, end=end, lookback_days=lookback_days)
        start = start or default_start
        end = end or default_end
    source_interval = SOURCE_INTERVAL[interval]
    db_path = db_path or history.default_db_path()
    if fetch:
        result = await history.get_history(symbol, source_interval, start, end, source, db_path=db_path,
                                           **history_kwargs)
        raw, status, message, used = result["bars"], result["status"], result["message"], result["used_source"]
    else:
        start_ms, end_ms = history.to_ms(start), history.to_ms(end, end=True)
        raw = await asyncio.to_thread(_read_cache, db_path, symbol, source_interval, start_ms, end_ms)
        used = raw[0]["source"] if raw else None
        status = "ok" if raw else "empty"
        message = "" if raw else "No cached bars for this window; run with fetch to download history."
    bars = await asyncio.to_thread(to_engine_bars, raw, interval)
    if len(bars) > max_bars:
        bars = bars[-max_bars:]
        message = (message + " " if message else "") + f"Capped to the most recent {max_bars} bars."
    return {"symbol": symbol, "horizon": spec.name, "interval": interval,
            "interval_minutes": INTERVAL_MINUTES[interval], "bars": bars, "status": status,
            "message": message.strip(), "source": used,
            "start": start.isoformat() if isinstance(start, datetime) else str(start),
            "end": end.isoformat() if isinstance(end, datetime) else str(end)}


# --------------------------------------------------------------------------- folds and requests

def session_groups(bars: list[dict]) -> list[tuple[int, int]]:
    """[(first index, end index)) per Eastern session date, in order."""
    groups, current, first = [], None, 0
    for index, bar in enumerate(bars):
        day = _parse(bar["timestamp"]).astimezone(EASTERN).date()
        if day != current:
            if current is not None:
                groups.append((first, index))
            current, first = day, index
    if current is not None:
        groups.append((first, len(bars)))
    return groups


def walk_forward_folds(bars: list[dict], spec: FoldSpec, *, max_folds: int = MAX_FOLDS) -> list[dict]:
    """Rolling session-based folds: train = ``train_sessions`` sessions, then test = the next
    ``test_sessions`` sessions; the window steps by ``test_sessions``. Tests never overlap, every
    train bar precedes every test bar. Only the most recent ``max_folds`` folds are kept.
    Each fold: {"fold", "train": (lo, hi), "test": (lo, hi)} as bar index ranges."""
    groups = session_groups(bars)
    folds, start = [], 0
    while start + spec.train_sessions + spec.test_sessions <= len(groups):
        train_groups = groups[start:start + spec.train_sessions]
        test_groups = groups[start + spec.train_sessions:start + spec.train_sessions + spec.test_sessions]
        folds.append({"train": (train_groups[0][0], train_groups[-1][1]),
                      "test": (test_groups[0][0], test_groups[-1][1])})
        start += spec.step_sessions
    folds = folds[-max_folds:] if max_folds else folds
    for number, fold in enumerate(folds, 1):
        fold["fold"] = number
        fold["train_start"], fold["train_end"] = bars[fold["train"][0]]["timestamp"], bars[fold["train"][1] - 1]["timestamp"]
        fold["test_start"], fold["test_end"] = bars[fold["test"][0]]["timestamp"], bars[fold["test"][1] - 1]["timestamp"]
    return folds


def horizon_request(symbol: str, horizon: str, interval: str, *, start=None, end=None, **overrides):
    """A BacktestRequest preset for the horizon (session handling, delay, time exit, tax)."""
    from .backtest import BacktestRequest
    spec = get_horizon(horizon)
    if interval not in spec.intervals:
        raise ValueError(f"{spec.name} trades {', '.join(spec.intervals)} bars, not {interval}.")
    now = datetime(2000, 1, 3, 14, 30, tzinfo=UTC)
    values = dict(
        symbol=symbol.upper(), source="history", start=start or now, end=end or now + timedelta(days=1),
        strategy="ema_cross", interval_minutes=INTERVAL_MINUTES[interval], horizon=spec.name,
        flatten_eod=spec.flat_by_close, max_hold_bars=spec.max_hold_bars.get(interval),
        risk_pct=0.005, stop_atr=1.5, target_atr=3.0, starting_equity=10_000, tax_rate=0.35,
    )
    values.update(overrides)
    return BacktestRequest(**values)
