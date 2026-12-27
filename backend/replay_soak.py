"""Deterministic replay and soak verification for the server-side paper entry and exit engines.

The harness drives the REAL production engines with a simulated clock:

* ``paper_automation.start_automation`` starts runs with a horizon and its ``exits.default_profile`` (or a
  scenario-specific profile built from it with ``dataclasses.replace``);
* ``automation_engine.EntryEngine.claim_pass`` claims completed candles (deterministic SMA, no model call);
* ``paper.process_live_account`` is the local paper venue: it fills pending orders at the first trade print
  received after submission (no look-ahead);
* ``paper_automation.monitor_exits`` is the Tier 1 exit engine (stops, targets, trails, scale-outs, session and
  0DTE flattens, retries), with option quotes and the option venue injected through its ``option_quotes`` and
  ``submit`` seams (the same seams the unit tests use).

Every recorded print is followed by one engine "pass" (venue, entry and exit steps in a seeded order, because
the three backend tasks run independently in production), plus heartbeat passes during quiet periods. After
every pass an :class:`InvariantChecker` re-derives the trading invariants from the SQLite ledger independently
of the engine code. The database is a disposable file migrated by the normal startup migrations.

No thread offloading (the background ``run`` loops are never started), no network and no model calls: the model
and network entry points are patched to record and raise, and any recorded call is an invariant failure (the
exit engine swallows exceptions, so raising alone would not be enough).
"""
from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time as dtime, timedelta
from decimal import Decimal
import hashlib
import heapq
import json
import os
from pathlib import Path
import random
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from typing import Callable, Sequence
from unittest.mock import patch
from zoneinfo import ZoneInfo

from . import automation_engine, costs, decisions, exits, news_watch, option_chain, paper, paper_automation, risk, venues
from . import recommend  # noqa: F401  (imported so the simulated clock also patches its datetime)
from .observations import SOURCE, initialize_database, record_observation
from .timeframes import trading_bounds


ET = ZoneInfo("America/New_York")
_REAL_DATETIME = datetime
UNIVERSE = ("SPY", "QQQ", "AAPL", "NVDA", "TSLA", "MSFT")
SYMBOL_BASE = {"SPY": 600.0, "QQQ": 520.0, "AAPL": 250.0, "NVDA": 180.0, "TSLA": 400.0, "MSFT": 480.0}
HORIZONS = ("scalp", "intraday", "swing")
HORIZON_INTERVAL = {"scalp": "1m", "intraday": "15m", "swing": "1d"}
TRADING_DAY = date(2026, 12, 15)                 # a regular Tuesday session (EST, UTC-5)
SESSION_OPEN = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
SESSION_CLOSE = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)
STARTING_CASH = Decimal("100000")
RISK_OVERRIDES = {"risk_pct": 0.005, "max_position_pct": 0.25, "atr_period": 5}

# Independent copies of the engine's contract (the checker must not read the module constants it verifies).
FRESH_MS = 60_000                                # a price older than this never triggers a price-based exit
SESSION_FLATTEN_ET = dtime(15, 55)               # live session flatten (close minus 5 minutes)
ZERO_DTE_FLATTEN_ET = dtime(15, 30)
ZERO_DTE_DEADLINE_ET = dtime(15, 45)
FLAT_GRACE = timedelta(minutes=3)                # flatten fires, the SELL routes and fills on the next print
RETRY_GRACE = timedelta(seconds=75)              # after EXIT_RETRY_SECONDS: the next 1m bar plus pass spacing
ENTRY_LEAD = timedelta(minutes=5)                # no entry inside this lead before the run profile's flatten time
ERROR_RETRY = timedelta(minutes=5)               # an error position (exit failed for good) is retried this often
SANDBOX_SOURCE = "Webull sandbox"
PRICE_EXIT_REASONS = frozenset({
    "stop_loss", "trailing_stop", "break_even_stop", "event_tighten", "take_profit", "scale_out",
})
STOP_REASONS = frozenset({"stop_loss", "trailing_stop", "break_even_stop", "event_tighten"})
TIME_EXIT_REASONS = frozenset({"session_flatten", "zero_dte_flatten", "time_cutoff", "event_flatten", "max_hold"})
_EPS = 1e-9

DEFAULT_SCENARIOS = (
    "normal_trend", "chop", "gap_down_stop", "gap_up", "halt_stale", "wide_spread",
    "volatile_scale_out", "zero_dte_flatten", "exit_rejected", "option_delayed_quotes", "multi_day_swing",
)
SCENARIO_HORIZONS = {name: ("scalp", "intraday") for name in DEFAULT_SCENARIOS}
SCENARIO_HORIZONS["multi_day_swing"] = ("swing",)

INVARIANTS = (
    "no_hot_path_io", "engine_no_errors", "nonnegative_quantity", "position_reconciliation", "no_double_sell",
    "single_exit_in_flight", "cash_conservation", "stop_ratchets_only", "no_stale_price_exit", "stop_enforced",
    "fill_at_next_print", "gap_stop_at_open", "no_entry_after_flatten", "session_flatten", "overnight_gate",
    "exit_failure_handled", "restart_preserves",
)


# --- Market data -------------------------------------------------------------------------------------------

def _cents(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01")))


@dataclass(frozen=True)
class MinuteBar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int = 1_000
    prints: str = "full"          # "full": open twice, both extremes, close; "ohlc": four prints;
                                  # "oc": open twice and close (high/low equal them); "single": one print

    def __post_init__(self):
        if self.time.tzinfo is None:
            raise ValueError("MinuteBar time must include a timezone.")
        if self.time.second or self.time.microsecond:
            raise ValueError("MinuteBar time must be the start of a minute.")
        if self.low > min(self.open, self.close) + _EPS or self.high < max(self.open, self.close) - _EPS:
            raise ValueError("MinuteBar OHLC is inconsistent.")
        if self.prints not in ("full", "ohlc", "oc", "single"):
            raise ValueError("Unknown print mode.")
        if self.prints == "oc" and (self.high != max(self.open, self.close) or self.low != min(self.open, self.close)):
            raise ValueError("An open/close bar has no separate extremes.")

    def ticks(self) -> tuple["Tick", ...]:
        """Trade prints inside the minute. Direction decides whether the high or the low prints first."""
        at = lambda second: self.time + timedelta(seconds=second)
        if self.prints == "single":
            return (Tick(at(30), self.close, "print"),)
        if self.prints == "oc":
            return (Tick(at(1), self.open, "open"), Tick(at(2), self.open, "open2"), Tick(at(58), self.close, "close"))
        first, second = (("low", self.low), ("high", self.high)) if self.close >= self.open else \
            (("high", self.high), ("low", self.low))
        middle = (Tick(at(20), first[1], first[0]), Tick(at(40), second[1], second[0]))
        if self.prints == "ohlc":
            return (Tick(at(1), self.open, "open"), *middle, Tick(at(58), self.close, "close"))
        # The opening price prints twice, so a market order routed on the first print fills at the open.
        return (Tick(at(1), self.open, "open"), Tick(at(2), self.open, "open2"), *middle,
                Tick(at(58), self.close, "close"))


@dataclass(frozen=True)
class Tick:
    time: datetime                # source (market) time of the trade
    price: float
    kind: str = "print"
    received: datetime | None = None   # receipt time when it differs (late or delayed delivery)

    @property
    def received_at(self) -> datetime:
        return self.received or self.time


@dataclass(frozen=True)
class Quote:
    """Level 1 quote. Stock scenarios log them; option scenarios serve them through the fake broker seam."""
    time: datetime                # quote time at the source
    bid: float
    ask: float
    last: float
    bid_size: int = 100
    ask_size: int = 100
    delayed: bool = False
    source: str = "synthetic"
    received: datetime | None = None

    @property
    def received_at(self) -> datetime:
        return self.received or self.time

    @property
    def spread_pct(self) -> float:
        mid = (self.bid + self.ask) / 2
        return 0.0 if mid <= 0 else (self.ask - self.bid) / mid

    def to_level1(self) -> dict:
        stamp = int(self.time.timestamp() * 1000)
        return {
            "bid": self.bid, "ask": self.ask, "last": self.last,
            "bid_size": self.bid_size, "ask_size": self.ask_size,
            "quote_time_ms": stamp, "recv_ts_ms": int(self.received_at.timestamp() * 1000), "time": stamp,
            "delayed": self.delayed, "delay": 15 if self.source == SANDBOX_SOURCE else 0, "source": self.source,
        }

    def is_live(self, now: datetime) -> bool:
        """Independent restatement of the live-quote rule: real time, not sandbox, at most FRESH_MS old."""
        if self.delayed or self.source == SANDBOX_SOURCE:
            return False
        return abs((now - self.time).total_seconds() * 1000) <= FRESH_MS


@dataclass(frozen=True)
class ReplayScenario:
    name: str
    seed: int
    symbol: str
    horizon: str
    bars: tuple[MinuteBar, ...]
    start_at: datetime                                  # run start; earlier prints are recorded history
    end_at: datetime
    extra_ticks: tuple[Tick, ...] = ()                  # out-of-band prints (late deliveries)
    quotes: tuple[Quote, ...] = ()                      # stock L1 (logged) or option quotes (served)
    notes: tuple[str, ...] = ()
    profile_changes: tuple[tuple[str, object], ...] = ()
    reject_exits: int = 0                               # local-venue rejections of the first N exit orders
    restarts: tuple[datetime, ...] = ()
    restart_on_pending_exit: bool = False               # restart between an exit's submission and its fill
    overnight: bool = False                             # INVEST_ALLOW_OVERNIGHT=1 at the start
    drop_overnight_at: datetime | None = None           # restart with the opt-in removed (carry flatten)
    option: dict | None = None                          # {"code", "entry", "qty", "at", "stop_pct", ...}
    expect: tuple[str, ...] = ()                        # behaviours this scenario must exercise


@dataclass(frozen=True)
class InvariantFailure:
    name: str
    detail: str
    step: str


# --- Clock -----------------------------------------------------------------------------------------------

@dataclass
class SimClock:
    current: datetime

    def __post_init__(self):
        if self.current.tzinfo is None:
            raise ValueError("SimClock requires a timezone-aware datetime.")
        self.current = self.current.astimezone(UTC)

    def set(self, moment: datetime) -> datetime:
        if moment.tzinfo is None:
            raise ValueError("SimClock requires a timezone-aware datetime.")
        if moment.astimezone(UTC) < self.current:
            raise ValueError("SimClock cannot move backwards.")
        self.current = moment.astimezone(UTC)
        return self.current

    def advance(self, **delta) -> datetime:
        return self.set(self.current + timedelta(**delta))

    def datetime_type(self):
        clock = self

        class _Meta(type):
            # Patched modules keep ``isinstance(value, datetime)`` checks working for ordinary datetimes.
            def __instancecheck__(cls, instance):
                return isinstance(instance, _REAL_DATETIME)

            def __subclasscheck__(cls, subclass):
                return issubclass(subclass, _REAL_DATETIME)

        class ClockDateTime(datetime, metaclass=_Meta):
            @classmethod
            def now(cls, tz=None):
                return clock.current.replace(tzinfo=None) if tz is None else clock.current.astimezone(tz)

            @classmethod
            def utcnow(cls):
                return clock.current.replace(tzinfo=None)

        return ClockDateTime


# --- Scenario builders -------------------------------------------------------------------------------------

def _et(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime.combine(day, dtime(hour, minute, second), ET).astimezone(UTC)


class _Path:
    """Seeded minute-bar path builder. Prices are cents; time advances one minute per bar."""

    def __init__(self, seed: int, symbol: str, start: datetime, label: str):
        self.rng = random.Random(f"{label}:{seed}:{symbol}")
        self.price = _cents(SYMBOL_BASE.get(symbol, 100.0) * (1 + self.rng.uniform(-0.02, 0.02)))
        self.time = start
        self.bars: list[MinuteBar] = []
        self._gap_open: float | None = None

    def bar(self, close: float, *, wick: float | None = None, prints: str = "full", open_: float | None = None):
        opened = _cents(open_ if open_ is not None else (self._gap_open if self._gap_open is not None else self.price))
        self._gap_open = None
        close = _cents(max(0.5, close))
        wick = self.price * 0.0008 if wick is None else wick
        high = _cents(max(opened, close) + abs(self.rng.gauss(0, wick)) + 0.01)
        low = _cents(max(0.01, min(opened, close) - abs(self.rng.gauss(0, wick)) - 0.01))
        if prints == "oc":
            high, low = max(opened, close), min(opened, close)
        self.bars.append(MinuteBar(self.time, opened, high, low, close,
                                   500 + self.rng.randrange(5_000), prints))
        self.price, self.time = close, self.time + timedelta(minutes=1)
        return self

    def walk(self, minutes: int, drift_bp: float, vol_bp: float, *, prints: str = "full"):
        for _ in range(minutes):
            self.bar(self.price * (1 + (drift_bp + self.rng.gauss(0, vol_bp)) / 10_000), prints=prints)
        return self

    def decline(self, minutes: int, step_bp: float = 6.0, *, prints: str = "ohlc"):
        """Strictly falling closes: the 2/3 SMA pair stays crossed down, so no entry can trigger."""
        for _ in range(minutes):
            self.bar(self.price * (1 - (step_bp + abs(self.rng.gauss(0, 2))) / 10_000), prints=prints)
        return self

    def cross_up(self, *, prints: str = "full"):
        """One bar closing above 2a - b (a, b the previous two closes): forces a 2/3 SMA up-cross."""
        a, b = self.bars[-2].close, self.bars[-1].close
        return self.bar(b + 2 * (a - b) + b * 0.004, prints=prints)

    def toward(self, target: float, minutes: int, vol_bp: float = 3.0, *, prints: str = "ohlc"):
        start = self.price
        for index in range(1, minutes + 1):
            anchor = start + (target - start) * index / minutes
            noise = 0 if index == minutes else anchor * self.rng.gauss(0, vol_bp) / 10_000
            self.bar(anchor + noise, prints=prints)
        return self

    def bucket_decline(self, buckets: int, minutes: int, step_bp: float = 25.0):
        for _ in range(buckets):
            self.toward(self.price * (1 - (step_bp + abs(self.rng.gauss(0, 4))) / 10_000), minutes)
        return self

    def bucket_cross_up(self, minutes: int, *, prints: str = "full"):
        closes = [self.bars[-1 - k * minutes].close for k in range(2)]   # last two bucket closes
        b, a = closes
        return self.toward(b + 2 * (a - b) + b * 0.006, minutes, prints=prints)

    def skip(self, minutes: int):
        self.time += timedelta(minutes=minutes)
        return self

    def jump(self, moment: datetime):
        if moment < self.time:
            raise ValueError("A path cannot jump backwards.")
        self.time = moment
        return self

    def gap(self, pct: float):
        """The next bar opens ``pct`` away from the last close and the path continues from that level."""
        self._gap_open = _cents(self.price * (1 + pct))
        self.price = self._gap_open
        return self

    def sparse(self, until: datetime, every: int, vol_bp: float = 8.0):
        while self.time < until:
            self.bar(self.price * (1 + self.rng.gauss(0, vol_bp) / 10_000), prints="single", wick=0)
            self.time = min(self.time + timedelta(minutes=every - 1), max(until, self.time))
        return self


def _warmup(path: _Path, horizon: str) -> datetime:
    """Recorded history (no engine passes) that ends just before a forced 2/3 SMA up-cross; returns the run
    start. Scalp: 12 falling 1m bars. Intraday: six falling 15m buckets."""
    if horizon == "intraday":
        path.bucket_decline(6, 15)
        start = path.time
        path.bucket_cross_up(15)
    else:
        path.decline(12)
        start = path.time
        path.cross_up()
    return start


def _active_prints(horizon: str) -> str:
    """15m runs act on 15m candles: open (twice) and close prints per minute keep the 1m exit path exact at a
    lower cost; the 15m candles still get their range from the minute-to-minute moves."""
    return "full" if horizon == "scalp" else "oc"


def _late_window(path: _Path, *, sparse_every: int = 20, from_et: tuple[int, int] = (15, 48)):
    """Quiet midday (single prints) and the closing window with full prints through 16:00 ET."""
    path.sparse(_et(TRADING_DAY, *from_et), sparse_every)
    path.walk(int((SESSION_CLOSE - path.time).total_seconds() // 60), 0, 4, prints="oc")
    return path


def _scenario(name, seed, symbol, horizon, path, start, **extra) -> ReplayScenario:
    end = extra.pop("end_at", None) or max(SESSION_CLOSE, path.time) + timedelta(minutes=2)
    return ReplayScenario(name, seed, symbol, horizon, tuple(path.bars), start, end, **extra)


def normal_trend_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    path = _Path(seed, symbol, SESSION_OPEN, "trend")
    start = _warmup(path, horizon)
    path.walk(30 if horizon == "scalp" else 45, 3.0, 4.0, prints=_active_prints(horizon))
    _late_window(path)
    return _scenario("normal_trend", seed, symbol, horizon, path, start, expect=("entry", "exit"))


def chop_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    path = _Path(seed, symbol, SESSION_OPEN, "chop")
    start = _warmup(path, horizon)
    for minute in range(30 if horizon == "scalp" else 60):
        swing = 18 if (minute // (1 if horizon == "scalp" else 15)) % 2 else -18
        path.bar(path.price * (1 + (swing + path.rng.gauss(0, 3)) / 10_000), prints=_active_prints(horizon))
    _late_window(path)
    return _scenario("chop", seed, symbol, horizon, path, start, expect=("entry",))


def gap_down_through_stop_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    """Entry, a short climb, a news halt (no prints, heartbeat passes only), then a reopen far below the stop.
    The engine restarts during the halt with the position open, and again while the stop exit is pending."""
    path = _Path(seed, symbol, SESSION_OPEN, "gapdown")
    start = _warmup(path, horizon)
    path.walk(2, 2.0, 1.0)
    halt_at = path.time
    path.skip(12).gap(-0.035 - path.rng.uniform(0, 0.01)).walk(15, 0.0, 4.0, prints=_active_prints(horizon))
    _late_window(path)
    return _scenario("gap_down_stop", seed, symbol, horizon, path, start,
                     restarts=(halt_at + timedelta(minutes=6),), restart_on_pending_exit=True,
                     notes=("Halt reopens below the stop; the stop exit must fill at the reopening print.",),
                     expect=("entry", "gap_stop", "restart", "restart_pending_exit"))


def gap_up_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    path = _Path(seed, symbol, SESSION_OPEN, "gapup")
    start = _warmup(path, horizon)
    path.walk(2, 2.0, 1.0).skip(5).gap(0.03 + path.rng.uniform(0, 0.01)).walk(10, -2.0, 4.0)
    _late_window(path)
    return _scenario("gap_up", seed, symbol, horizon, path, start, expect=("entry", "exit"))


def halt_stale_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    """A long halt with no prints; then a late-delivered print, received during the halt but stamped minutes
    earlier, far below the stop. Price exits must not fire on it; time exits still fire later."""
    path = _Path(seed, symbol, SESSION_OPEN, "halt")
    start = _warmup(path, horizon)
    path.walk(2, 2.0, 1.0)
    halt_at = path.time
    entry_ref = path.price
    path.skip(40).walk(10, 0.0, 3.0)
    late = Tick(halt_at + timedelta(minutes=8, seconds=10), _cents(entry_ref * 0.95), "late",
                received=halt_at + timedelta(minutes=25))
    _late_window(path)
    return _scenario("halt_stale", seed, symbol, horizon, path, start, extra_ticks=(late,),
                     profile_changes=(("max_hold_bars", None), ("target_atr", None)),
                     notes=("A delayed print stamped 17 minutes before receipt crosses the stop.",),
                     expect=("entry", "late_print"))


def wide_spread_quote_burst(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    """Bid/ask bounce prints during a non-executable spread burst. Stock exits act on prints only; the logged
    L1 quotes keep bid, ask, sizes and timestamps."""
    path = _Path(seed, symbol, SESSION_OPEN, "spread")
    start = _warmup(path, horizon)
    path.walk(3, 2.0, 1.0)
    burst_at = path.time
    mid = path.price
    quotes = []
    for second in range(0, 240, 15):
        moment = burst_at + timedelta(seconds=second)
        half = mid * (0.012 + path.rng.uniform(0, 0.006))
        quotes.append(Quote(moment, _cents(mid - half), _cents(mid + half), _cents(mid), 1, 2, False, "synthetic"))
    for minute in range(4):
        bid = min(q.bid for q in quotes[minute * 4:(minute + 1) * 4])
        ask = max(q.ask for q in quotes[minute * 4:(minute + 1) * 4])
        path.bar(mid, open_=mid if minute == 0 else None, wick=0)
        last = path.bars[-1]
        path.bars[-1] = replace(last, high=ask, low=bid)
    path.walk(15, 1.0, 4.0, prints=_active_prints(horizon))
    _late_window(path)
    return _scenario("wide_spread", seed, symbol, horizon, path, start, quotes=tuple(quotes),
                     notes=("Spread 2-4% of mid with size 1x2; prints bounce between bid and ask.",),
                     expect=("entry",))


def volatile_scale_out_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    path = _Path(seed, symbol, SESSION_OPEN, "volatile")
    start = _warmup(path, horizon)
    for _ in range(8):
        path.bar(path.price * (1 + (25 + path.rng.gauss(0, 6)) / 10_000), wick=path.price * 0.002)
    path.walk(30, -1.0, 18.0, prints=_active_prints(horizon))
    _late_window(path)
    return _scenario("volatile_scale_out", seed, symbol, horizon, path, start,
                     profile_changes=(("scale_out", ((0.5, 0.34), (1.0, 0.33))), ("target_atr", 2.5),
                                      ("max_hold_bars", None), ("trail_atr", None)),
                     expect=("entry", "scale_out"))


def zero_dte_late_flatten_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    """The stock profile flattens at 15:30 ET (zero_dte). No prints from 15:20 to 15:31 ET, so the flatten
    must fire on time alone; the SELL fills at the next print."""
    path = _Path(seed, symbol, SESSION_OPEN, "zerodte")
    start = _warmup(path, horizon)
    path.walk(4, 3.0, 2.0)
    path.sparse(_et(TRADING_DAY, 15, 20), 7, vol_bp=3.0).jump(_et(TRADING_DAY, 15, 31))
    path.walk(17, 0, 4, prints="oc")
    return _scenario("zero_dte_flatten", seed, symbol, horizon, path, start, end_at=_et(TRADING_DAY, 15, 50),
                     profile_changes=(("flatten", "zero_dte"), ("target_atr", None), ("max_hold_bars", None),
                                      ("trail_atr", None), ("breakeven_after_r", None), ("stop_atr", 6.0),
                                      ("signal_reversal", False), ("regime_exit", False)),
                     expect=("entry", "zero_dte_flatten"))


def exit_rejected_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    """The local venue rejects the first exit orders; the engine must retry or surface them, never drop
    them. Seeds alternate between one rejection (retried) and persistent rejection (surfaced as error)."""
    path = _Path(seed, symbol, SESSION_OPEN, "reject")
    start = _warmup(path, horizon)
    path.walk(2, 2.0, 1.0).gap(-0.03).walk(25, -1.0, 4.0, prints=_active_prints(horizon))
    _late_window(path)
    persistent = seed % 2 == 1
    return _scenario("exit_rejected", seed, symbol, horizon, path, start,
                     reject_exits=paper_automation.MAX_EXIT_ATTEMPTS if persistent else 1,
                     notes=("persistent venue rejection" if persistent else "one venue rejection",),
                     expect=("entry", "exit_rejected"))


def option_delayed_quotes_day(seed: int, symbol: str = "AAPL", horizon: str = "scalp") -> ReplayScenario:
    """A 0DTE long call (opened on a live quote) next to the stock run. Delayed sandbox and stale quotes cross
    the stop and the target; none may trigger a price exit. From 15:25 ET only sandbox quotes arrive, so the
    mandatory 15:30 ET flatten must route on a delayed quote. Odd seeds add one live quote below the stop."""
    path = _Path(seed, symbol, SESSION_OPEN, "option")
    start = _warmup(path, horizon)
    path.walk(25, 0.5, 4.0, prints=_active_prints(horizon))
    _late_window(path, from_et=(15, 20))
    underlying = SYMBOL_BASE.get(symbol, 100.0)
    strike = int(round(underlying))
    code = f"{symbol}{TRADING_DAY:%y%m%d}C{strike * 1000:08d}"
    entry = 2.0
    rng = random.Random(f"optq:{seed}:{symbol}")
    # Keep the intended stop/expiry ahead of the scalp profile's twelve-minute hold cap.
    opened = start + timedelta(minutes=3, seconds=5) if seed % 2 else _et(TRADING_DAY, 15, 19)
    quotes = [Quote(opened - timedelta(seconds=2), 1.98, 2.02, 2.0, 50, 50, False, "Schwab")]
    moment = opened + timedelta(seconds=20)
    live_stop_at = opened + timedelta(minutes=8) if seed % 2 else None
    active_until, late_from = opened + timedelta(minutes=30), _et(TRADING_DAY, 15, 20)
    while moment < _et(TRADING_DAY, 15, 50):
        roll = rng.random()
        in_band = _cents(entry * (1 + rng.uniform(-0.15, 0.2)))
        if live_stop_at and moment >= live_stop_at:
            quotes.append(Quote(live_stop_at, 1.10, 1.15, 1.12, 20, 20, False, "Schwab"))
            moment, live_stop_at = live_stop_at + timedelta(seconds=30), None
            continue
        if moment >= _et(TRADING_DAY, 15, 25):
            quotes.append(Quote(moment - timedelta(minutes=15), in_band - 0.6, in_band - 0.55, in_band - 0.6,
                                10, 10, True, SANDBOX_SOURCE, received=moment))
        elif roll < 0.2:   # delayed sandbox quote far below the stop
            quotes.append(Quote(moment - timedelta(minutes=15), 0.9, 0.95, 0.9, 10, 10, True, SANDBOX_SOURCE,
                                received=moment))
        elif roll < 0.35:  # real-time source but stale: stamped five minutes ago, above the target
            quotes.append(Quote(moment - timedelta(minutes=5), 3.6, 3.65, 3.6, 10, 10, False, "Schwab",
                                received=moment))
        else:
            quotes.append(Quote(moment, in_band, _cents(in_band + 0.04), in_band, 30, 30, False, "Schwab"))
        quiet = active_until <= moment < late_from
        moment += timedelta(minutes=20) if quiet else timedelta(seconds=20 + rng.randrange(40))
    option = {"code": code, "entry": entry, "qty": 3, "at": opened, "stop_pct": 0.35, "take_profit_pct": 0.6}
    return _scenario("option_delayed_quotes", seed, symbol, horizon, path, start, quotes=tuple(quotes),
                     option=option, expect=("option_open", "option_stop" if seed % 2 else "zero_dte_flatten"))


def multi_day_swing_sequence(seed: int, symbol: str = "AAPL", horizon: str = "swing") -> ReplayScenario:
    """Five recorded daily sessions (falling closes, sparse prints), then live days with the overnight opt-in:
    the day-1 signal enters at the day-2 open, carries overnight, and day 3 either gaps down through the
    stop (even seeds) or the opt-in is removed at a restart, so the carried position must be flattened."""
    days = []
    probe = TRADING_DAY - timedelta(days=12)
    while len(days) < 9:
        if trading_bounds(datetime.combine(probe, dtime(15, 0), UTC), "RTH"):
            days.append(probe)
        probe += timedelta(days=1)
    history, live = days[:5], days[5:]
    path = _Path(seed, symbol, _et(history[0], 9, 30), "swing")
    for day in history:
        path.jump(_et(day, 9, 30))
        path.toward(path.price * (1 - (90 + abs(path.rng.gauss(0, 20))) / 10_000), 4, 20.0, prints="ohlc")
        path.jump(_et(day, 15, 59)).bar(path.price * (1 - 0.001), prints="ohlc")
    first = live[0]
    start = _et(first, 9, 30)
    path.jump(start)
    a, b = path.bars[-6].close, path.bars[-1].close           # previous two daily closes
    path.sparse(_et(first, 15, 30), 30, vol_bp=15.0)
    path.toward(b + 2 * (a - b) + b * 0.01, 29, 4.0, prints="oc")
    gap_day = seed % 2 == 0
    entry_day, second = live[1], live[2]
    path.jump(_et(entry_day, 9, 30)).walk(6, 2.0, 6.0).sparse(_et(entry_day, 15, 50), 30, vol_bp=15.0)
    path.walk(10, 2.0, 4.0, prints="oc")
    path.jump(_et(second, 9, 30))
    if gap_day:
        path.gap(-0.08)
    path.walk(6, 0.0, 6.0).sparse(_et(second, 15, 50), 30, vol_bp=20.0).walk(10, 0.0, 6.0, prints="oc")
    third = live[3]
    path.jump(_et(third, 9, 30)).walk(6, 2.0, 6.0).sparse(_et(third, 15, 55), 45).walk(5, 0.0, 4.0, prints="oc")
    drop = None if gap_day else _et(second, 9, 30) - timedelta(seconds=30)
    return ReplayScenario("multi_day_swing", seed, symbol, "swing", tuple(path.bars), start,
                          _et(third, 16, 5), overnight=True, drop_overnight_at=drop,
                          notes=("gap down through the stop on day 3" if gap_day else
                                 "overnight opt-in removed at a restart before day 3",),
                          expect=("entry", "carry", "gap_stop" if gap_day else "carry_flatten"))


SCENARIO_BUILDERS: dict[str, Callable[..., ReplayScenario]] = {
    "normal_trend": normal_trend_day,
    "chop": chop_day,
    "gap_down_stop": gap_down_through_stop_day,
    "gap_up": gap_up_day,
    "halt_stale": halt_stale_day,
    "wide_spread": wide_spread_quote_burst,
    "volatile_scale_out": volatile_scale_out_day,
    "zero_dte_flatten": zero_dte_late_flatten_day,
    "exit_rejected": exit_rejected_day,
    "option_delayed_quotes": option_delayed_quotes_day,
    "multi_day_swing": multi_day_swing_sequence,
}


def build_scenario(name: str, seed: int, symbol: str = "AAPL", horizon: str | None = None) -> ReplayScenario:
    if name not in SCENARIO_BUILDERS:
        raise ValueError(f"Unknown replay scenario: {name}.")
    horizon = horizon or SCENARIO_HORIZONS[name][0]
    if horizon not in SCENARIO_HORIZONS[name]:
        raise ValueError(f"Scenario {name} supports horizons {SCENARIO_HORIZONS[name]}, not {horizon}.")
    if symbol not in SYMBOL_BASE:
        raise ValueError(f"Symbol {symbol} is outside the replay universe {UNIVERSE}.")
    return SCENARIO_BUILDERS[name](seed, symbol, horizon)


# --- Invariants --------------------------------------------------------------------------------------------

def _flatten_time(profile: dict | None, moment: datetime) -> datetime | None:
    """When a run's positions must be flat on ``moment``'s ET date (None: may hold overnight)."""
    if not profile:
        return None
    flatten = profile.get("flatten")
    if profile.get("horizon") == "swing" or flatten == "none":
        return None
    day = moment.astimezone(ET).date()
    if flatten == "zero_dte":
        return datetime.combine(day, ZERO_DTE_FLATTEN_ET, ET).astimezone(UTC)
    return datetime.combine(day, SESSION_FLATTEN_ET, ET).astimezone(UTC)


def _rows(connection, sql, params=()):
    return [dict(row) for row in connection.execute(sql, params)]


@dataclass
class PassContext:
    now: datetime
    step: str
    engine_events: Sequence[tuple] = ()
    entry_events: Sequence[tuple] = ()
    trigger: Tick | None = None                  # latest print received by ``now``
    overnight_allowed: bool = False


class InvariantChecker:
    """Trading invariants re-derived from the SQLite ledger after every pass. Stateful across passes."""

    NAMES = INVARIANTS

    def __init__(self, db_path: Path, initial_cash: Decimal = STARTING_CASH, *, book: str = "live"):
        self.db_path = Path(db_path)
        self.book = book
        self.initial_cash = Decimal(initial_cash)
        self.passes = {name: 0 for name in self.NAMES}
        self.failures: list[InvariantFailure] = []
        self.forbidden_calls: list[str] = []
        self.option_exit_calls: list[dict] = []         # filled by the harness' option venue
        self.previous_stops: dict[str, float] = {}
        self.seen_orders: set[int] = set()
        self.seen_fills: set[int] = set()
        self.order_context: dict[int, dict] = {}        # order id -> trigger, stop and reason when first seen
        self.rejected_exits: dict[int, dict] = {}
        self.error_positions: set[str] = set()          # every position that was ever surfaced as error
        self.open_last_check: set[str] = set()
        self.checked_option_calls = 0
        self.stats = {"entries": 0, "exits": 0, "scale_outs": 0, "rejections": 0, "gap_stops": 0,
                      "price_exits": 0, "time_exits": 0, "surfaced_errors": 0,
                      "fees": Decimal(0)}            # the local paper venue charges no fees

    # -- bookkeeping
    def _fail(self, name: str, detail: str, step: str):
        failure = InvariantFailure(name, detail, step)
        if failure not in self.failures:
            self.failures.append(failure)

    def _result(self, name: str, problems: list, step: str):
        if problems:
            self._fail(name, "; ".join(str(p) for p in problems[:4]), step)
        else:
            self.passes[name] += 1

    def fail(self, name: str, detail: str, step: str):
        self._fail(name, detail, step)

    def ok(self, name: str):
        self.passes[name] += 1

    # -- snapshot
    def _read(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            data = {
                "positions": _rows(connection, "SELECT * FROM automation_positions ORDER BY created_at, id"),
                "orders": _rows(connection, "SELECT * FROM paper_orders WHERE account_id=? ORDER BY id", (self.book,)),
                "fills": _rows(connection, """SELECT f.rowid AS fill_rowid, f.order_id, f.observation_id, f.price,
                                              f.executed_at, o.side, o.quantity, o.symbol, o.request_id
                                              FROM paper_fills f JOIN paper_orders o ON o.id=f.order_id
                                              WHERE o.account_id=? ORDER BY f.rowid""", (self.book,)),
                "account": dict(connection.execute("SELECT * FROM paper_accounts WHERE id=?", (self.book,)).fetchone()
                                or {}),
                "holdings": {row[0]: int(row[1]) for row in connection.execute(
                    "SELECT symbol, shares FROM paper_positions WHERE account_id=?", (self.book,))},
                "contracts": {row[0]: int(row[1]) for row in connection.execute(
                    "SELECT code, qty FROM contracts WHERE book=?", (self.book,))},
                "settings": {row[0]: json.loads(row[1]) if row[1] else None for row in connection.execute(
                    "SELECT run, exit_profile FROM automation_run_settings")},
            }
            account = data["account"]
            if account.get("symbol"):
                data["holdings"][account["symbol"]] = int(account.get("shares") or 0)
            data["equity"] = paper_automation.portfolio_equity(connection, self.book)
            data["marks"] = {}
            for symbol in data["holdings"]:
                row = connection.execute(
                    """SELECT source_message_json ->> '$.price' FROM observations WHERE ticker=? AND source=?
                       ORDER BY source_time_ms DESC, id DESC LIMIT 1""", (symbol, SOURCE)).fetchone()
                data["marks"][symbol] = Decimal(str(row[0])) if row else None
        return data

    def _freshest_ms(self, symbol: str, now: datetime) -> int | None:
        with closing(sqlite3.connect(self.db_path)) as connection:
            row = connection.execute(
                "SELECT max(source_time_ms) FROM observations WHERE ticker=? AND source=? AND received_at_utc<=?",
                (symbol, SOURCE, now.astimezone(UTC).isoformat(timespec="microseconds"))).fetchone()
        return row[0] if row and row[0] is not None else None

    def _next_print(self, order: dict) -> tuple[int, Decimal] | None:
        """Independent restatement of the venue rule: the first print received after submission whose market
        time is not before the submission (a market order never fills on an older trade), moved against the order by
        the modeled half-spread and slippage (costs.fill_friction). A limit or stop order skips prints that do not meet
        its trigger; a limit order (the daily next-open entry) then fills at the observed print, which met its limit."""
        submitted = datetime.fromisoformat(order["submitted_at"])
        with closing(sqlite3.connect(self.db_path)) as connection:
            for row_id, source_ms, price in connection.execute(
                    """SELECT id, source_time_ms, source_message_json ->> '$.price' FROM observations
                       WHERE source=? AND ticker=? AND id>? AND received_at_utc>? ORDER BY received_at_utc, id""",
                    (SOURCE, order["symbol"], order["after_id"], order["submitted_at"])):
                if source_ms < int(submitted.timestamp() * 1000):
                    continue
                market = Decimal(str(price))
                order_type = order.get("order_type") or "market"
                if order_type != "market":
                    # AC2-7: a resting limit or stop fills on the first print that meets its trigger, not the first print.
                    target = Decimal(str(order["trigger_price"]))
                    at_or_below = (order["side"] == "buy") == (order_type == "limit")
                    if not (market <= target if at_or_below else market >= target):
                        continue
                if order_type == "limit":
                    return row_id, market
                friction = Decimal(str(round(costs.fill_friction(order["symbol"], float(market)), 6)))
                return row_id, market + friction if order["side"] == "buy" else market - friction
        return None

    # -- the check
    def check(self, ctx: PassContext):
        data = self._read()
        positions, orders, fills = data["positions"], data["orders"], data["fills"]
        by_id = {p["id"]: p for p in positions}
        now, step = ctx.now, ctx.step

        self._result("no_hot_path_io", [f"forbidden call: {c}" for c in self.forbidden_calls], step)
        errors = [e for e in ctx.engine_events if len(e) >= 2 and "error" in e[1:]] + \
            [e for e in ctx.entry_events if e[-1] == "error"]
        self._result("engine_no_errors", [f"engine error event {e}" for e in errors], step)

        # Per-position fill accounting from the ledger.
        order_by_id = {o["id"]: o for o in orders}
        filled = {f["order_id"]: f for f in fills}
        entry_qty, sold_qty, pending_sell, pending_count, exit_orders = {}, {}, {}, {}, {}
        for p in positions:
            order = order_by_id.get(p["entry_order"]) if p["entry_order"] is not None else None
            entry_qty[p["id"]] = int(order["quantity"]) if order and order["id"] in filled else 0
        for o in orders:
            if o["side"] != "sell":
                continue
            pid = o["request_id"].split("-")[1] if o["request_id"].startswith("exit-") else None
            if pid is None or pid not in by_id:
                continue
            exit_orders.setdefault(pid, []).append(o)
            if o["id"] in filled:
                sold_qty[pid] = sold_qty.get(pid, 0) + int(o["quantity"])
            elif o["status"] == "pending":
                pending_sell[pid] = pending_sell.get(pid, 0) + int(o["quantity"] or 0)
                pending_count[pid] = pending_count.get(pid, 0) + 1

        # nonnegative_quantity: managed quantities are never negative and never exceed what is held.
        problems = []
        for p in positions:
            if p["quantity"] < 0:
                problems.append(f"{p['id'][:8]} quantity {p['quantity']}")
            if p["status"] in ("open", "exiting") and p["venue"] == "local":
                held = data["holdings"].get(p["code"], 0) if p["instrument"] == "stock" else \
                    data["contracts"].get(p["code"], 0)
                if p["status"] == "exiting" and p["exit_order"] in filled:
                    held += int(order_by_id[p["exit_order"]]["quantity"])   # sold, settlement pending
                if p["quantity"] > held:
                    problems.append(f"{p['id'][:8]} manages {p['quantity']} but {held} held")
        for symbol, shares in data["holdings"].items():
            if shares < 0:
                problems.append(f"{symbol} account shares {shares}")
        self._result("nonnegative_quantity", problems, step)

        # position_reconciliation: managed quantity == entry fill - filled exit sells; every held share belongs
        # to an active or surfaced (error) position; a closed position sold everything it bought.
        problems = []
        accounted = {}
        for p in positions:
            if p["instrument"] != "stock":
                continue
            remainder = entry_qty[p["id"]] - sold_qty.get(p["id"], 0)
            expected = remainder
            exit_order = order_by_id.get(p["exit_order"]) if p["exit_order"] is not None else None
            if p["status"] == "exiting" and exit_order and exit_order["id"] in filled:
                expected += int(exit_order["quantity"])     # filled by the venue, not yet settled by the engine
            if p["status"] in ("open", "exiting") and p["quantity"] != expected:
                problems.append(f"{p['id'][:8]} quantity {p['quantity']} != bought-sold {expected}")
            if p["status"] == "closed" and remainder != 0:
                problems.append(f"{p['id'][:8]} closed with {remainder} unsold shares (dropped)")
            if p["status"] in ("pending", "open", "exiting", "error"):
                accounted[p["code"]] = accounted.get(p["code"], 0) + remainder
        for symbol, shares in data["holdings"].items():
            if shares != accounted.get(symbol, 0):
                problems.append(f"{symbol} account holds {shares}, managed positions account for "
                                f"{accounted.get(symbol, 0)}")
        self._result("position_reconciliation", problems, step)

        # no_double_sell: per position and per account, sells (filled plus pending) never exceed buys.
        problems = []
        for p in positions:
            if p["instrument"] == "stock" and sold_qty.get(p["id"], 0) + pending_sell.get(p["id"], 0) > entry_qty[p["id"]]:
                problems.append(f"{p['id'][:8]} sold {sold_qty.get(p['id'], 0)} + pending "
                                f"{pending_sell.get(p['id'], 0)} > bought {entry_qty[p['id']]}")
        bought = sum(int(o["quantity"]) for o in orders if o["side"] == "buy" and o["id"] in filled)
        sold = sum(int(o["quantity"]) for o in orders if o["side"] == "sell" and o["id"] in filled)
        if sold > bought:
            problems.append(f"account sold {sold} > bought {bought}")
        stray = [o["id"] for o in orders if o["side"] == "sell" and not o["request_id"].startswith("exit-")
                 and o["status"] != "rejected"]
        if stray:
            problems.append(f"sell orders outside the exit engine for managed runs: {stray}")
        self._result("no_double_sell", problems, step)

        # single_exit_in_flight: at most one pending exit per position, and it is the position's exit_order.
        problems = []
        for pid, count in pending_count.items():
            p = by_id[pid]
            if count > 1:
                problems.append(f"{pid[:8]} has {count} pending exit orders")
            pending_ids = [o["id"] for o in exit_orders[pid] if o["status"] == "pending"]
            if p["status"] != "exiting" or p["exit_order"] not in pending_ids:
                problems.append(f"{pid[:8]} pending exit {pending_ids} not tracked (status {p['status']}, "
                                f"exit_order {p['exit_order']})")
        self._result("single_exit_in_flight", problems, step)

        # cash_conservation: an independent average-cost ledger over the fills reproduces cash, shares, cost
        # basis and realized P&L exactly; equity = cash + marks = start + realized + unrealized - fees.
        problems = []
        cash, realized = self.initial_cash, Decimal(0)
        shares, basis = {}, {}
        for f in fills:
            qty, price, symbol = int(f["quantity"]), Decimal(f["price"]), f["symbol"]
            if f["side"] == "buy":
                cash -= qty * price
                shares[symbol] = shares.get(symbol, 0) + qty
                basis[symbol] = basis.get(symbol, Decimal(0)) + qty * price
            else:
                held = shares.get(symbol, 0)
                cost = basis.get(symbol, Decimal(0)) if held == qty else \
                    (basis.get(symbol, Decimal(0)) * qty / held if held else Decimal(0))
                cash += qty * price
                realized += qty * price - cost
                shares[symbol] = held - qty
                basis[symbol] = basis.get(symbol, Decimal(0)) - cost
        account = data["account"]
        if account:
            if Decimal(account["cash"]) != cash:
                problems.append(f"cash {account['cash']} != ledger {cash}")
            if Decimal(account["realized"]) != realized:
                problems.append(f"realized {account['realized']} != ledger {realized}")
            if cash < 0:
                problems.append(f"negative cash {cash}")
        for symbol, qty in shares.items():
            if data["holdings"].get(symbol, 0) != qty:
                problems.append(f"{symbol} shares {data['holdings'].get(symbol, 0)} != ledger {qty}")
        marked = cash
        unrealized = Decimal(0)
        for symbol, qty in shares.items():
            if qty:
                mark = data["marks"].get(symbol)
                mark = mark if mark is not None else basis[symbol] / qty
                marked += qty * mark
                unrealized += qty * mark - basis[symbol]
        expected = self.initial_cash + realized + unrealized - self.stats["fees"]
        if abs(marked - expected) > Decimal("0.000001"):    # average cost divides; compare past 1e-6
            problems.append(f"cash+marks {marked} != start+realized+unrealized-fees {expected}")
        reported = data["equity"]
        if reported is not None and not data["contracts"] and Decimal(reported["equity"]) != marked:
            problems.append(f"portfolio_equity {reported['equity']} != cash+marks {marked}")
        self._result("cash_conservation", problems, step)

        # stop_ratchets_only: an open position's active stop only moves in its favour.
        problems = []
        for p in positions:
            if not p["exit_state"] or p["status"] == "pending":
                continue
            state = json.loads(p["exit_state"])["state"]
            stop = float(state["stop"])
            prior = self.previous_stops.get(p["id"])
            if prior is not None and ((state["side"] == "long" and stop < prior - _EPS) or
                                      (state["side"] == "short" and stop > prior + _EPS)):
                problems.append(f"{p['id'][:8]} stop {prior} -> {stop}")
            self.previous_stops[p["id"]] = stop if prior is None else (
                max(prior, stop) if state["side"] == "long" else min(prior, stop))
        self._result("stop_ratchets_only", problems, step)

        # New orders: record their trigger and check freshness / time gates at submission.
        stale_problems, entry_problems, overnight_problems = [], [], []
        for o in orders:
            if o["id"] in self.seen_orders:
                continue
            self.seen_orders.add(o["id"])
            submitted = datetime.fromisoformat(o["submitted_at"])
            if o["side"] == "buy":
                self.stats["entries"] += 1
                position = next((p for p in positions if p["entry_order"] == o["id"]), None)
                profile = data["settings"].get(position["run"]) if position else None
                deadline = _flatten_time(profile, submitted)
                if deadline is not None and submitted >= deadline - ENTRY_LEAD:
                    entry_problems.append(f"buy order {o['id']} submitted {o['submitted_at']} after the entry cutoff "
                                          f"{(deadline - ENTRY_LEAD).isoformat()} (flatten {deadline.isoformat()})")
                if profile and profile.get("horizon") == "swing" and not ctx.overnight_allowed:
                    overnight_problems.append(f"swing buy order {o['id']} without INVEST_ALLOW_OVERNIGHT=1")
                continue
            pid = o["request_id"].split("-")[1] if o["request_id"].startswith("exit-") else None
            position = by_id.get(pid)
            if position is None:
                continue
            reason = position["exit_reason"]
            state = json.loads(position["exit_state"])["state"] if position["exit_state"] else None
            self.order_context[o["id"]] = {"reason": reason, "trigger": ctx.trigger,
                                           "stop": None if state is None else float(state["stop"]),
                                           "pending": (json.loads(position["exit_state"]) or {}).get("pending")
                                           if position["exit_state"] else None}
            if reason in PRICE_EXIT_REASONS:
                self.stats["price_exits"] += 1
                freshest = self._freshest_ms(position["code"], now)
                age = None if freshest is None else now.timestamp() * 1000 - freshest
                if age is None or age > FRESH_MS:
                    stale_problems.append(f"{reason} exit order {o['id']} routed with freshest print "
                                          f"{None if age is None else round(age / 1000, 1)}s old")
            elif reason in TIME_EXIT_REASONS:
                self.stats["time_exits"] += 1
        for call in self.option_exit_calls[self.checked_option_calls:]:
            if call["reason"] in PRICE_EXIT_REASONS and not call["live"]:
                stale_problems.append(f"option {call['reason']} routed on a non-live quote {call['quote']}")
        self.checked_option_calls = len(self.option_exit_calls)
        self._result("no_stale_price_exit", stale_problems, step)

        # New fills: fill at the next print (no look-ahead, no favourable price) and gap stops at the open.
        fill_problems, gap_problems = [], []
        for f in fills:
            if f["fill_rowid"] in self.seen_fills:
                continue
            self.seen_fills.add(f["fill_rowid"])
            order = order_by_id[f["order_id"]]
            expected_print = self._next_print(order)
            price = Decimal(f["price"])
            if expected_print is None or expected_print != (f["observation_id"], price):
                fill_problems.append(f"order {order['id']} filled at {price} (obs {f['observation_id']}), next "
                                     f"print after submission is {expected_print}")
            if order["side"] != "sell" or order["id"] not in self.order_context:
                continue
            context = self.order_context[order["id"]]
            self.stats["exits"] += 1
            if context["reason"] == "scale_out" and context.get("pending"):
                self.stats["scale_outs"] += 1
            trigger, stop = context["trigger"], context["stop"]
            submitted = datetime.fromisoformat(order["submitted_at"])
            # A gap: the stop exit was routed on the bar's opening print, which was already through the stop.
            if context["reason"] in STOP_REASONS and trigger is not None and stop is not None and \
                    trigger.kind == "open" and trigger.price < stop - 0.005 and \
                    timedelta(0) <= submitted - trigger.received_at <= timedelta(seconds=1):
                self.stats["gap_stops"] += 1
                if price > Decimal(str(trigger.price)) or price >= Decimal(str(stop)):
                    gap_problems.append(f"gap through stop {stop}: open {trigger.price}, filled at {price}")
        self._result("fill_at_next_print", fill_problems, step)
        self._result("gap_stop_at_open", gap_problems, step)

        # stop_enforced: an open profile position whose latest fresh print is through its stop has an exit
        # in flight (positions that became open in this pass have not been evaluated yet).
        problems = []
        currently_open = set()
        for p in positions:
            if p["status"] != "open" or not p["exit_state"] or p["instrument"] != "stock":
                continue
            currently_open.add(p["id"])
            if p["id"] not in self.open_last_check or ctx.trigger is None:
                continue
            if p["exit_at"] and now - datetime.fromisoformat(p["exit_at"]) < timedelta(
                    seconds=paper_automation.EXIT_RETRY_SECONDS):
                continue
            state = json.loads(p["exit_state"])["state"]
            fresh = (now - ctx.trigger.time).total_seconds() * 1000 <= FRESH_MS and \
                ctx.trigger.time >= datetime.fromisoformat(p["opened_at"])
            through = ctx.trigger.price <= float(state["stop"]) if state["side"] == "long" else \
                ctx.trigger.price >= float(state["stop"])
            if fresh and through and state["remaining_quantity"] > 0:
                problems.append(f"{p['id'][:8]} open with fresh print {ctx.trigger.price} through stop "
                                f"{state['stop']}")
        self.open_last_check = currently_open
        self._result("stop_enforced", problems, step)

        # session_flatten: after the flatten time (+grace) a flat-at-close run holds nothing.
        problems = []
        for p in positions:
            if p["status"] not in ("pending", "open", "exiting"):
                continue
            profile = data["settings"].get(p["run"])
            deadline = _flatten_time(profile, now)
            due = None if deadline is None else deadline + FLAT_GRACE
            if p["instrument"] == "option":
                expiry = option_chain.contract(p["code"])["expiry"]
                if expiry == now.astimezone(ET).date().isoformat():
                    # 0DTE contracts: flatten from 15:30 ET, flat by the 15:45 ET deadline.
                    due = datetime.combine(now.astimezone(ET).date(), ZERO_DTE_DEADLINE_ET, ET).astimezone(UTC)
            if not ctx.overnight_allowed and profile and deadline is None and p["opened_at"] and \
                    datetime.fromisoformat(p["opened_at"]).astimezone(ET).date() < now.astimezone(ET).date():
                # Carried past a close without the opt-in: flattened at the first pass of the new session.
                due = datetime.combine(now.astimezone(ET).date(), dtime(9, 30), ET).astimezone(UTC) + FLAT_GRACE
            if due is not None and now >= due:
                entry = order_by_id.get(p["entry_order"]) if p["entry_order"] is not None else None
                late = entry is not None and deadline is not None and \
                    datetime.fromisoformat(entry["submitted_at"]) >= deadline - ENTRY_LEAD
                # A position entered after the flatten time is the entry gate's failure, reported there.
                (entry_problems if late else problems).append(
                    f"{p['id'][:8]} still {p['status']} at {now.isoformat()} (flatten "
                    f"{(deadline or due).isoformat()}{', entered after it' if late else ''})")
        self._result("session_flatten", problems, step)
        self._result("no_entry_after_flatten", entry_problems, step)
        self._result("overnight_gate", overnight_problems, step)

        # exit_failure_handled: a rejected exit is surfaced on the position and retried (time exits always,
        # price exits while the trigger persists: see stop_enforced) or the position is marked error.
        problems = []
        for o in orders:
            if o["side"] != "sell" or o["status"] != "rejected" or not o["request_id"].startswith("exit-"):
                continue
            pid = o["request_id"].split("-")[1]
            record = self.rejected_exits.setdefault(o["id"], {"pid": pid, "seen": now,
                                                               "reason": self.order_context.get(o["id"], {}).get("reason")})
            if record["seen"] == now:
                self.stats["rejections"] += 1
            p = by_id.get(pid)
            if p is None:
                continue
            later = [x for x in exit_orders.get(pid, []) if x["id"] > o["id"]]
            if p["status"] == "closed" and not any(x["id"] in filled for x in later):
                remainder = entry_qty[pid] - sold_qty.get(pid, 0)
                if remainder:
                    problems.append(f"{pid[:8]} closed after rejected exit {o['id']} with {remainder} unsold")
            if p["status"] == "open" and not later and not p["note"]:
                problems.append(f"{pid[:8]} rejected exit {o['id']} not surfaced on the position")
            if p["status"] == "error" and "manual action" not in (p["note"] or ""):
                problems.append(f"{pid[:8]} error without a manual-action note")
            if record["reason"] in TIME_EXIT_REASONS and p["status"] == "open" and not later and \
                    now - record["seen"] > timedelta(seconds=paper_automation.EXIT_RETRY_SECONDS) + RETRY_GRACE:
                problems.append(f"{pid[:8]} {record['reason']} exit rejected at {record['seen'].isoformat()} and "
                                "not retried")
        # An error position (exit failed for good) stays with the exit engine: retried every ERROR_RETRY, never
        # abandoned (its shares are protected from strategy sells by no_double_sell / position_reconciliation).
        for p in positions:
            if p["status"] != "error":
                continue
            self.error_positions.add(p["id"])
            if p["exit_at"] and now - datetime.fromisoformat(p["exit_at"]) > ERROR_RETRY + RETRY_GRACE:
                problems.append(f"{p['id'][:8]} in error since {p['exit_at']} and not retried")
        self.stats["surfaced_errors"] = len(self.error_positions)
        self._result("exit_failure_handled", problems, step)
        return data


# --- Harness -----------------------------------------------------------------------------------------------

@dataclass
class ReplayResult:
    scenario: str
    seed: int
    symbol: str
    horizon: str
    events: list[dict]
    invariant_passes: dict[str, int]
    failures: list[InvariantFailure]
    stats: dict = field(default_factory=dict)
    exercised: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.failures

    def event_bytes(self) -> bytes:
        return json.dumps(self.events, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()

    def digest(self) -> str:
        return hashlib.sha256(self.event_bytes()).hexdigest()

    def reproduction(self) -> str:
        return (f"python -m scripts.run_replay_soak --replay {self.scenario} --seed {self.seed} "
                f"--symbols {self.symbol} --horizons {self.horizon}")

    def to_dict(self, *, events: bool = True) -> dict:
        out = {
            "scenario": self.scenario, "seed": self.seed, "symbol": self.symbol, "horizon": self.horizon,
            "passed": self.passed, "digest": self.digest(),
            "invariant_passes": dict(sorted(self.invariant_passes.items())),
            "failures": [asdict(item) for item in self.failures], "stats": self.stats,
            "exercised": list(self.exercised), "missing": list(self.missing),
            "reproduction": self.reproduction(),
        }
        if events:
            out["events"] = self.events
        return out


def _backend_modules_with_datetime():
    for name, module in sorted(sys.modules.items()):
        if (name.startswith("backend.") and ".tests" not in name and module is not None
                and getattr(module, "datetime", None) is datetime):
            yield module


class ReplayHarness:
    """One deterministic scenario run against a disposable migrated SQLite ledger."""

    PASS_DELAY = timedelta(milliseconds=500)
    HEARTBEAT = timedelta(seconds=30)

    def __init__(self, db_path: Path, scenario: ReplayScenario, *, horizon: str | None = None):
        horizon = horizon or scenario.horizon
        if horizon not in HORIZON_INTERVAL:
            raise ValueError(f"Unsupported horizon: {horizon}.")
        self.db_path = Path(db_path).resolve()
        self.scenario = scenario
        self.horizon = horizon
        self.interval = HORIZON_INTERVAL[horizon]
        first = min([b.time for b in scenario.bars] + [scenario.start_at])
        self.clock = SimClock(first - timedelta(seconds=1))
        self.rng = random.Random(f"passes:{scenario.name}:{scenario.seed}:{scenario.symbol}:{horizon}")
        self.events: list[dict] = []
        self.checker: InvariantChecker | None = None
        self.engine: automation_engine.EntryEngine | None = None
        self.run_id: str | None = None
        self.latest: Tick | None = None
        self.rejections_left = scenario.reject_exits
        self.exercised: set[str] = set()
        self._aliases: dict[str, str] = {}
        self._restarted_pending = False
        self._overnight = scenario.overnight
        self._seq = 0
        self._queue: list = []
        self._statuses: dict[str, str] = {}
        self._quotes = sorted(scenario.quotes, key=lambda q: (q.received_at, q.time))

    # -- aliases and log
    def alias(self, value, kind: str) -> str | None:
        if value is None:
            return None
        key = f"{kind}:{value}"
        if key not in self._aliases:
            count = sum(1 for k in self._aliases if k.startswith(kind + ":"))
            self._aliases[key] = f"{kind[0].upper()}{count + 1}"
        return self._aliases[key]

    def log(self, kind: str, **payload):
        entry = {"t": self.clock.current.isoformat(timespec="milliseconds"), "event": kind}
        entry.update({key: value for key, value in payload.items() if value not in (None, [], {})})
        self.events.append(entry)

    # -- guards
    def _guarded(self):
        stack = ExitStack()
        clock_type = self.clock.datetime_type()
        for module in _backend_modules_with_datetime():
            if module.__name__ == __name__:
                continue
            stack.enter_context(patch.object(module, "datetime", clock_type))

        def forbid(label):
            def blocked(*_args, **_kwargs):
                self.checker.forbidden_calls.append(label)
                raise AssertionError(f"{label} entered the deterministic hot path")
            return blocked

        stack.enter_context(patch.object(option_chain, "quotes", forbid("option_chain.quotes (network)")))
        stack.enter_context(patch.object(venues, "submit", forbid("venues.submit (broker)")))
        stack.enter_context(patch.object(decisions, "request_decision", forbid("decisions.request_decision (model)")))
        stack.enter_context(patch.object(paper_automation, "request_decision",
                                         forbid("paper_automation.request_decision (model)")))
        # A replay never reads live news verdicts, also when it runs inside a process that has some.
        stack.enter_context(patch.object(news_watch, "material", lambda *_args, **_kwargs: False))
        stack.enter_context(patch.object(socket.socket, "connect", forbid("socket.connect (network)")))
        stack.enter_context(patch.object(socket, "create_connection", forbid("socket.create_connection (network)")))
        stack.enter_context(patch.object(socket, "getaddrinfo", forbid("socket.getaddrinfo (network)")))
        try:
            import httpx2
        except ImportError:   # pragma: no cover - httpx2 is a declared dependency
            httpx2 = None
        if httpx2 is not None:
            stack.enter_context(patch.object(httpx2.Client, "send", forbid("httpx2.Client.send (network)")))
            stack.enter_context(patch.object(httpx2.AsyncClient, "send", forbid("httpx2.AsyncClient.send (network)")))
        # Disposable ledger: skip fsync on connections to this file only. SQLite isolation, locking and
        # visibility are unchanged; only crash durability of a throwaway file is given up.
        target = str(self.db_path.resolve())
        real_connect = sqlite3.connect

        def connect(database, *args, **kwargs):
            connection = real_connect(database, *args, **kwargs)
            if target in str(database):
                connection.execute("PRAGMA synchronous=OFF")
            return connection

        stack.enter_context(patch.object(sqlite3, "connect", connect))
        keeper = stack.enter_context(closing(real_connect(self.db_path)))   # avoids a WAL checkpoint per close
        keeper.execute("SELECT 1").fetchone()
        stack.enter_context(patch.dict(os.environ, {
            "INVEST_ALLOW_OVERNIGHT": "1" if self._overnight else "", exits.EVENT_CALENDAR_ENV: "",
            "INVEST_PAPER_TEST_MODE": "", "OPENAI_API_KEY": "", "WEBULL_API_KEY": "", "WEBULL_API_SECRET": "",
            "WEBULL_PAPER_API_KEY": "", "WEBULL_PAPER_API_SECRET": "",
        }))
        return stack

    # -- timeline
    def _push(self, moment: datetime, kind: str, payload=None):
        self._seq += 1
        heapq.heappush(self._queue, (moment, self._seq, kind, payload))

    def _timeline(self):
        start = self.scenario.start_at
        ticks = sorted([t for bar in self.scenario.bars for t in bar.ticks()] + list(self.scenario.extra_ticks),
                       key=lambda t: (t.received_at, t.time))
        for tick in ticks:
            self._push(tick.received_at, "print", tick)
        self._push(start, "start")
        if self.scenario.option:
            self._push(self.scenario.option["at"], "option_open")
        for moment in self.scenario.restarts:
            self._push(moment, "restart")
        if self.scenario.drop_overnight_at:
            self._push(self.scenario.drop_overnight_at, "drop_overnight")
        # Heartbeat passes through quiet periods (stale data) and at the flatten deadlines.
        live = [t.received_at for t in ticks if t.received_at >= start]
        stale = timedelta(milliseconds=FRESH_MS + 5_000)
        for before, after in zip([start] + live, live + [self.scenario.end_at]):
            gap = after - before
            if gap > stale + timedelta(seconds=10):
                # Quiet period: a pass once the last price is stale, one mid-gap and one before the next print.
                for moment in (before + stale, before + gap / 2, after - timedelta(seconds=5)):
                    self._push(moment.replace(microsecond=0), "heartbeat")
            elif gap > self.HEARTBEAT:
                self._push((before + gap / 2).replace(microsecond=0), "heartbeat")
        for quote in self._quotes:
            if start < quote.received_at < self.scenario.end_at:
                self._push(quote.received_at + timedelta(milliseconds=250), "heartbeat")
        days = sorted({t.astimezone(ET).date() for t in live})
        for day in days:
            for at in (dtime(15, 30, 1), dtime(15, 45, 1), dtime(15, 55, 1), dtime(15, 58, 30)):
                moment = datetime.combine(day, at, ET).astimezone(UTC)
                if start < moment < self.scenario.end_at:
                    self._push(moment, "heartbeat")
        self._push(self.scenario.end_at, "end")

    # -- setup and steps
    def initialize(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        initialize_database(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("UPDATE paper_accounts SET cash=? WHERE id='live'", (str(STARTING_CASH),))
        self.checker = InvariantChecker(self.db_path, STARTING_CASH)

    def _profile(self) -> exits.ExitProfile:
        profile = exits.default_profile(self.horizon)
        changes = dict(self.scenario.profile_changes)
        return replace(profile, **changes) if changes else profile

    def _record(self, tick: Tick):
        stamp = int(tick.time.timestamp() * 1000)
        half = 0.01      # a one-cent half-spread, liquid: the live stream stores Level 1 with each print
        record_observation(self.db_path, {
            "id": self.scenario.symbol, "price": tick.price, "time": stamp, "kind": "stock_snapshot",
            "bid": round(tick.price - half, 4), "ask": round(tick.price + half, 4), "bid_size": 100, "ask_size": 100,
            "last": tick.price, "quote_time_ms": stamp, "recv_ts_ms": int(tick.received_at.timestamp() * 1000),
        }, tick.received_at)
        if self.latest is None or tick.time >= self.latest.time:
            self.latest = tick

    def _start(self):
        profile = self._profile()
        settings = paper_automation.AutomationStart(
            symbol=self.scenario.symbol, book="live", mode="sma", interval=self.interval, short=2, long=3,
            horizon=self.horizon, exit_profile=profile.to_dict(), gate_acknowledged=True,
            legacy_mode=self.horizon in ("scalp", "intraday") or self.scenario.option is not None,
            risk_overrides=RISK_OVERRIDES)
        state = paper_automation.start_automation(self.db_path, settings)
        self.run_id = state["run"]["id"]
        self.engine = self._new_engine()
        if self.scenario.quotes and not self.scenario.option:
            widest = max(self.scenario.quotes, key=lambda q: q.spread_pct)
            self.log("level1_quotes", count=len(self.scenario.quotes), widest=widest.to_level1(),
                     widest_spread_pct=round(widest.spread_pct, 6))
        self.log("run_started", run=self.alias(self.run_id, "run"), horizon=self.horizon, interval=self.interval,
                 profile=profile.to_dict(), overnight=self._overnight)

    def _new_engine(self):
        def decide(*_args, **_kwargs):
            self.checker.forbidden_calls.append("EntryEngine.decide (model)")
            raise AssertionError("model call entered the deterministic SMA path")
        return automation_engine.EntryEngine(self.db_path, "Recorded replay", decide=decide)

    def _open_option(self):
        spec = self.scenario.option
        now = self.clock.current
        plan = risk.build_exit_plan(spec["entry"], stop_pct=spec["stop_pct"], take_profit_pct=spec["take_profit_pct"],
                                    expiry=option_chain.contract(spec["code"])["expiry"], now=now)
        with paper.transaction(self.db_path) as connection:
            run = paper_automation._run(connection, self.run_id)
            paper_automation._insert_position(
                connection, run, {"id": None, "symbol": self.scenario.symbol}, code=spec["code"],
                instrument="option", venue="local", quantity=spec["qty"], entry_price=spec["entry"], plan=plan,
                sizing={}, gates={"ok": True, "reasons": []}, opened_at=now.isoformat())
            connection.execute("INSERT OR REPLACE INTO contracts VALUES (?, ?, ?, ?, ?, ?)",
                               (self.checker.book, spec["code"], spec["qty"],
                                str(Decimal(str(spec["entry"])) * 100 * spec["qty"]), str(spec["entry"]),
                                now.isoformat()))
        self.exercised.add("option_open")
        self.log("option_opened", code=spec["code"], qty=spec["qty"], entry=spec["entry"],
                 stop=plan.stop_loss, target=plan.take_profit)

    def _option_quote(self) -> Quote | None:
        now, latest = self.clock.current, None
        for quote in self._quotes:
            if quote.received_at > now:
                break
            latest = quote
        return latest

    def _option_feed(self, codes):
        quote = self._option_quote()
        return {code: quote.to_level1() for code in codes} if quote else {}

    def _option_venue(self, db, book, code, option, side, qty, limit, ref, job=None):
        """Fake option venue (same seam as the unit tests): books the ticket at the limit and the contracts."""
        quote = self._option_quote()
        with closing(sqlite3.connect(db)) as reader:
            row = reader.execute("SELECT exit_reason FROM automation_positions WHERE code=? AND status='exiting'",
                                 (code,)).fetchone()
        reason = row[0] if row else None
        self.checker.option_exit_calls.append({
            "reason": reason, "live": bool(quote and quote.is_live(self.clock.current)),
            "quote": None if quote is None else [quote.bid, quote.source, quote.delayed, quote.time.isoformat()]})
        if reason in ("zero_dte_flatten", "time_cutoff"):
            self.exercised.add("zero_dte_flatten")
        elif reason == "stop_loss":
            self.exercised.add("option_stop")
        with paper.transaction(db) as connection:
            held = connection.execute("SELECT qty FROM contracts WHERE book=? AND code=?", (book, code)).fetchone()
            remaining = (held[0] if held else 0) - qty if side == "SELL" else (held[0] if held else 0) + qty
            if remaining < 0:
                raise ValueError("Simulated venue: not enough contracts.")
            connection.execute("UPDATE contracts SET qty=? WHERE book=? AND code=?", (remaining, book, code))
            connection.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                               (ref, book, code, side, qty, str(limit), "filled", self.clock.current.isoformat(), None))
        self.log("option_fill", side=side, qty=qty, price=str(limit), reason=reason)
        return "filled", f"{side} {qty} {code} at {limit}"

    def _venue_step(self):
        if self.rejections_left > 0:
            with paper.transaction(self.db_path) as connection:
                pending = connection.execute(
                    "SELECT id FROM paper_orders WHERE side='sell' AND status='pending' AND request_id LIKE 'exit-%' "
                    "ORDER BY id").fetchall()
                for (order_id,) in pending[:self.rejections_left]:
                    connection.execute("UPDATE paper_orders SET status='rejected', reason=? WHERE id=?",
                                       ("Simulated venue rejection.", order_id))
                    self.rejections_left -= 1
                    self.exercised.add("exit_rejected")
                    self.log("venue_rejected", order=order_id)
        paper.process_live_account(self.db_path)
        return ()

    def _entry_step(self):
        events, awaiting = self.engine.claim_pass(now=self.clock.current)
        if awaiting:
            self.checker.forbidden_calls.append(f"{len(awaiting)} job(s) awaiting a model review")
        return events

    def _exit_step(self):
        return paper_automation.monitor_exits(self.db_path, now=self.clock.current, option_quotes=self._option_feed,
                                              submit=self._option_venue)

    def _pass(self, label: str):
        steps = ["venue", "entry", "exit"]
        self.rng.shuffle(steps)
        entry_events, exit_events = (), []
        for name in steps:
            if name == "venue":
                self._venue_step()
            elif name == "entry":
                entry_events = self._entry_step()
            else:
                exit_events = self._exit_step()
        before_orders = set(self.checker.seen_orders)
        before_fills = set(self.checker.seen_fills)
        data = self.checker.check(PassContext(
            self.clock.current, label, exit_events, entry_events, self.latest,
            os.environ.get("INVEST_ALLOW_OVERNIGHT") == "1"))
        today = self.clock.current.astimezone(ET).date()
        if any(p["status"] in ("open", "exiting") and p["opened_at"] and
               datetime.fromisoformat(p["opened_at"]).astimezone(ET).date() < today for p in data["positions"]):
            self.exercised.add("carry")
        self._log_pass(data, entry_events, exit_events, before_orders, before_fills)
        if self.scenario.restart_on_pending_exit and not self._restarted_pending and any(
                o["side"] == "sell" and o["status"] == "pending" and o["id"] not in before_orders
                for o in data["orders"]):
            self._restarted_pending = True
            self._restart("restart_pending_exit")

    def _log_pass(self, data, entry_events, exit_events, before_orders, before_fills):
        orders = [o for o in data["orders"] if o["id"] not in before_orders]
        fills = [f for f in data["fills"] if f["fill_rowid"] not in before_fills]
        statuses = []
        for p in data["positions"]:
            alias = self.alias(p["id"], "position")
            if self._statuses.get(p["id"]) != p["status"]:
                self._statuses[p["id"]] = p["status"]
                statuses.append([alias, p["status"], p["quantity"], p["exit_reason"]])
        entries = [[e[2], e[3]] for e in entry_events if e[3] not in ("no_order", "already_handled")]
        engine = [[self.alias(e[0], "position"), *e[1:]] for e in exit_events]
        if not (orders or fills or statuses or entries or engine):
            return
        for e in exit_events:
            if e[1] == "partial":
                self.exercised.add("scale_out")
            if e[1] == "zero_dte_flatten":
                self.exercised.add("zero_dte_flatten")
            if e[1] == "session_flatten" and self.horizon == "swing" and not self._overnight:
                self.exercised.add("carry_flatten")
            if len(e) > 2 and e[2] in ("submitted", "closed", "partial"):
                self.exercised.add("exit")
        if any(o["side"] == "buy" for o in orders):
            self.exercised.add("entry")
        self.log("pass", entries=entries, engine=engine,
                 orders=[[o["id"], o["side"], o["quantity"], o["status"], o["reason"]] for o in orders],
                 fills=[[f["order_id"], f["side"], f["quantity"], f["price"]] for f in fills],
                 positions=statuses,
                 last=None if self.latest is None else [self.latest.kind, self.latest.price,
                                                        self.latest.time.isoformat()])

    def _snapshot(self) -> dict:
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.row_factory = sqlite3.Row
            return {
                "positions": _rows(connection, "SELECT * FROM automation_positions ORDER BY id"),
                "orders": _rows(connection, "SELECT * FROM paper_orders ORDER BY id"),
                "fills": _rows(connection, "SELECT * FROM paper_fills ORDER BY rowid"),
                "accounts": _rows(connection, "SELECT * FROM paper_accounts ORDER BY id"),
                "holdings": _rows(connection, "SELECT * FROM paper_positions ORDER BY account_id, symbol"),
                "contracts": _rows(connection, "SELECT * FROM contracts ORDER BY book, code"),
                "runs": _rows(connection, "SELECT id, enabled FROM paper_automation_runs ORDER BY id"),
            }

    def _restart(self, label: str):
        """Backend restart: drop every engine object and module cache, run startup recovery, resume."""
        before = self._snapshot()
        self.engine = None
        paper_automation._option_polled.clear()
        paper_automation._calendar_cache.clear()
        paper_automation.stop_previous_runs(self.db_path)
        after = self._snapshot()
        self.engine = self._new_engine()
        changed = sorted(key for key in before if before[key] != after[key])
        pending = [o["id"] for o in after["orders"] if o["status"] == "pending" and o["side"] == "sell"]
        if changed:
            self.checker.fail("restart_preserves", f"startup recovery changed {changed}", label)
        else:
            self.checker.ok("restart_preserves")
        self.exercised.add(label)
        self.log("restart", label=label, preserved=not changed, pending_exits=pending,
                 open=[self.alias(p["id"], "position") for p in after["positions"] if p["status"] in
                       ("open", "exiting")])
        self._pass(label)

    def _end_of_day(self):
        data = self.checker._read()
        active = [p for p in data["positions"] if p["status"] in ("pending", "open", "exiting")]
        summary = {
            "positions": [[self.alias(p["id"], "position"), p["status"], p["quantity"], p["exit_reason"],
                           p["exit_price"]] for p in data["positions"]],
            "cash": data["account"].get("cash"), "realized": data["account"].get("realized"),
            "holdings": data["holdings"], "orders": len(data["orders"]), "fills": len(data["fills"]),
        }
        stats = dict(self.checker.stats)
        slippage = Decimal(0)
        for o in data["orders"]:
            context = self.checker.order_context.get(o["id"])
            fill = next((f for f in data["fills"] if f["order_id"] == o["id"]), None)
            if context and fill and context["trigger"] is not None:
                slippage += (Decimal(str(context["trigger"].price)) - Decimal(fill["price"])) * int(o["quantity"])
        stats["slippage"] = str(slippage)
        stats["fees"] = str(stats["fees"])
        self.log("end", summary=summary, active=len(active), stats=stats)
        return stats

    def run(self) -> ReplayResult:
        self.initialize()
        self._timeline()
        with self._guarded():
            while self._queue:
                moment, _, kind, payload = heapq.heappop(self._queue)
                self.clock.set(max(moment, self.clock.current))
                if kind == "print":
                    self._record(payload)
                    if payload.kind == "late":
                        self.exercised.add("late_print")
                        self.log("late_print", price=payload.price, market_time=payload.time.isoformat())
                    if self.run_id is None:
                        continue
                    self.clock.set(self.clock.current + self.PASS_DELAY)
                    self._pass(f"print:{payload.received_at.isoformat()}")
                elif kind == "start":
                    self._start()
                    self._pass("start")
                elif kind == "option_open":
                    self._open_option()
                elif kind == "heartbeat" and self.run_id is not None:
                    self._pass(f"heartbeat:{moment.isoformat()}")
                elif kind == "restart":
                    self._restart("restart")
                elif kind == "drop_overnight":
                    self._overnight = False
                    os.environ["INVEST_ALLOW_OVERNIGHT"] = ""
                    self._restart("restart_without_overnight")
                elif kind == "end":
                    self._pass("end")
            stats = self._end_of_day()
        if self.checker.stats["gap_stops"]:
            self.exercised.add("gap_stop")
        missing = tuple(item for item in self.scenario.expect if item not in self.exercised)
        return ReplayResult(self.scenario.name, self.scenario.seed, self.scenario.symbol, self.horizon,
                            self.events, dict(self.checker.passes), list(self.checker.failures), stats,
                            tuple(sorted(self.exercised)), missing)


def check_swing_admission(db_path: Path, symbol: str = "AAPL") -> dict:
    """Swing refusal and opt-in through the real ``start_automation`` validation."""
    initialize_database(db_path)
    settings = paper_automation.AutomationStart(symbol=symbol, book="live", mode="sma", interval="1d",
                                                horizon="swing", gate_acknowledged=True)
    refused = None
    with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": ""}):
        try:
            paper_automation.start_automation(db_path, settings)
        except ValueError as error:
            refused = str(error)
    with patch.dict(os.environ, {"INVEST_ALLOW_OVERNIGHT": "1"}):
        state = paper_automation.start_automation(db_path, settings)
    return {"refused": refused, "accepted_run": bool(state["run"]["id"]),
            "refusal_mentions_flag": "INVEST_ALLOW_OVERNIGHT=1" in (refused or "")}


def _scratch_root() -> Path:
    root = Path(os.environ.get("BULLWARD_SOAK_TMP") or Path(".bullward-local") / "tmp")
    root.mkdir(parents=True, exist_ok=True)
    return root


def run_replay(scenario: ReplayScenario, *, db_path: Path | None = None) -> ReplayResult:
    """Run one (possibly hand-modified) scenario on a fresh migrated ledger."""
    if db_path is not None:
        return ReplayHarness(db_path, scenario).run()
    with TemporaryDirectory(dir=_scratch_root()) as directory:
        return ReplayHarness(Path(directory) / "replay.sqlite3", scenario).run()


def run_scenario(name: str, seed: int, *, symbol: str = "AAPL", horizon: str | None = None,
                 db_path: Path | None = None) -> ReplayResult:
    return run_replay(build_scenario(name, seed, symbol, horizon), db_path=db_path)


# --- Soak --------------------------------------------------------------------------------------------------

@dataclass
class SoakReport:
    seeds: int
    days: int
    horizons: tuple[str, ...]
    symbols: tuple[str, ...]
    scenarios: tuple[str, ...]
    runs: int
    invariant_passes: dict[str, int]
    invariant_failures: dict[str, int]
    failures: list[dict]
    first_failing_seed: int | None
    reproduction: str | None
    coverage_gaps: list[dict] = field(default_factory=list)
    seconds: float = 0.0
    digests: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict:
        return {
            "passed": self.passed, "seeds": self.seeds, "days": self.days, "horizons": list(self.horizons),
            "symbols": list(self.symbols), "scenarios": list(self.scenarios), "runs": self.runs,
            "invariant_passes": dict(sorted(self.invariant_passes.items())),
            "invariant_failures": dict(sorted(self.invariant_failures.items())),
            "first_failing_seed": self.first_failing_seed, "reproduction": self.reproduction,
            "failures": self.failures, "coverage_gaps": self.coverage_gaps, "seconds": round(self.seconds, 2),
            "digests": dict(sorted(self.digests.items())),
        }


def soak_plan(*, seeds: int, days: int, horizons: Sequence[str], symbols: Sequence[str],
              scenarios: Sequence[str] = DEFAULT_SCENARIOS) -> list[tuple[int, int, str, str, str, int]]:
    """Deterministic (seed, day, symbol, horizon, scenario, scenario_seed) plan: a seeded scenario mix."""
    plan = []
    for seed in range(seeds):
        rng = random.Random(f"soak:{seed}")
        for day in range(days):
            for symbol in symbols:
                for horizon in horizons:
                    allowed = [name for name in scenarios if horizon in SCENARIO_HORIZONS[name]]
                    if not allowed:
                        continue
                    plan.append((seed, day, symbol, horizon, rng.choice(allowed), seed * 1_000 + day))
    return plan


def run_soak(*, seeds: int = 20, days: int = 5, horizons: Sequence[str] = ("scalp", "intraday"),
             symbols: Sequence[str] = UNIVERSE, scenarios: Sequence[str] = DEFAULT_SCENARIOS,
             progress: Callable[[str], None] | None = None) -> SoakReport:
    import time as _time
    if seeds < 1 or days < 1:
        raise ValueError("seeds and days must be positive.")
    horizons, symbols, scenarios = tuple(horizons), tuple(symbols), tuple(scenarios)
    unknown = (set(horizons) - set(HORIZON_INTERVAL)) | (set(scenarios) - set(SCENARIO_BUILDERS)) | \
        (set(symbols) - set(SYMBOL_BASE))
    if unknown:
        raise ValueError(f"Unknown horizons, scenarios or symbols: {sorted(unknown)}.")
    began = _time.perf_counter()
    passes = {name: 0 for name in INVARIANTS}
    failed_counts = {name: 0 for name in INVARIANTS}
    failures, gaps, digests, runs = [], [], {}, 0
    for seed, day, symbol, horizon, name, scenario_seed in soak_plan(
            seeds=seeds, days=days, horizons=horizons, symbols=symbols, scenarios=scenarios):
        try:
            result = run_scenario(name, scenario_seed, symbol=symbol, horizon=horizon)
        except Exception as error:   # a harness crash is a failure, never a silent skip
            result = ReplayResult(name, scenario_seed, symbol, horizon, [], {},
                                  [InvariantFailure("harness_completion", f"{type(error).__name__}: {error}", "run")])
        runs += 1
        digests[f"{name}/{scenario_seed}/{symbol}/{horizon}"] = result.digest()
        for key, value in result.invariant_passes.items():
            passes[key] = passes.get(key, 0) + value
        for failure in result.failures:
            failed_counts[failure.name] = failed_counts.get(failure.name, 0) + 1
        if result.missing:
            gaps.append({"scenario": name, "seed": scenario_seed, "symbol": symbol, "horizon": horizon,
                         "missing": list(result.missing)})
        if not result.passed:
            excerpt = [e for e in result.events if e["event"] != "pass" or e.get("engine") or e.get("fills")]
            failures.append({
                "seed": seed, "day": day, "symbol": symbol, "horizon": horizon, "scenario": name,
                "scenario_seed": scenario_seed, "failures": [asdict(f) for f in result.failures],
                "reproduction": result.reproduction(), "event_excerpt": excerpt[-12:],
            })
        if progress:
            progress(f"{runs:4d} {name:22s} seed={scenario_seed:<6d} {symbol:5s} {horizon:8s} "
                     f"{'PASS' if result.passed else 'FAIL'}")
    first = failures[0] if failures else None
    return SoakReport(seeds, days, horizons, symbols, scenarios, runs, passes, failed_counts, failures,
                      None if first is None else first["seed"], None if first is None else first["reproduction"],
                      gaps, _time.perf_counter() - began, digests)


def write_report(report, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")


def format_summary(report: SoakReport) -> str:
    lines = [f"runs: {report.runs}   result: {'PASS' if report.passed else 'FAIL'}   "
             f"time: {report.seconds:.1f}s",
             f"first failing seed: {'-' if report.first_failing_seed is None else report.first_failing_seed}", "",
             f"{'invariant':26s} {'pass':>8s} {'fail':>6s}", f"{'-' * 26} {'-' * 8} {'-' * 6}"]
    for name in sorted(set(report.invariant_passes) | set(report.invariant_failures)):
        lines.append(f"{name:26s} {report.invariant_passes.get(name, 0):8d} "
                     f"{report.invariant_failures.get(name, 0):6d}")
    if report.coverage_gaps:
        lines.extend(("", f"coverage gaps (scenario behaviour not exercised): {len(report.coverage_gaps)}"))
        lines.extend(f"  {g['scenario']} seed={g['seed']} {g['symbol']} {g['horizon']}: {g['missing']}"
                     for g in report.coverage_gaps[:10])
    if report.failures:
        lines.extend(("", "failures:"))
        for item in report.failures[:10]:
            names = sorted({f["name"] for f in item["failures"]})
            lines.append(f"  seed={item['seed']} day={item['day']} {item['scenario']} {item['symbol']} "
                         f"{item['horizon']}: {names}")
        lines.extend(("", f"reproduce: {report.reproduction}"))
    return "\n".join(lines)
