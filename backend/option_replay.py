"""Portfolio replay on recorded option quotes (Prompt 101). Read-only on market data: no orders, no network, no models.

Causality. Everything advances on the capture times of ``option_history`` snapshots. A signal is acted on at the first
snapshot at or after it was decided, using that snapshot alone to choose and size a contract. The order then fills at the
NEXT snapshot of that underlying or not at all. Stops, targets, trims and signal exits work the same way: seen on one
snapshot, filled on the next. A signal that meets only untradable quotes may look again for ``entry_window_minutes``.

Prices. Buys pay the ask, sells get the bid, each leg with extra slippage and fees, up to the displayed size and in whole
contracts. A vertical fills both legs from one snapshot at one time or neither. A missing quote is never replaced by a
model: the event is rejected or waits, and the gap is reported as a coverage error that blocks qualification.

Evidence. A replay is a research screen, never a promotion. It can pass only on complete data for everything that was
asked for, on signals of a repeatable rule, and with at least one position opened and closed at recorded quotes.

Theory. Each trade also carries what the Lab's Black-Scholes model would have paid at the same moments. Those numbers
exist for comparison and can never qualify a strategy.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
import json
import logging
import math
import multiprocessing
import os
from statistics import median
import threading
import time
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from . import option_history as oh, option_strategy, risk
from .backtest import daily_ratio_metrics, max_drawdown
from .option_history import SLOT_MS, OptionHistoryError, iso, moment
from .paper import stamp, transaction
from .timeframes import EASTERN, INTERVAL_MINUTES, session_bounds

log = logging.getLogger("bullward.option_replay")

MAX_SIGNALS = 2_000
MAX_REPLAYS = 50                        # stored per profile
MAX_ACTIVE = 2
MAX_SECONDS = 900.0
WAIT_SLOTS = 2                          # a decision or a fill may miss one five-minute slot, not two
MAX_CHASE = 0.05                        # an entry is not filled more than 5% above its decision price
ENTRY_LEG_SKEW_MS, EXIT_LEG_SKEW_MS = 5_000, 60_000
EXIT_QUOTE_AGE_MS = 180_000             # as option_chain.executable
EXIT_SPOT_SKEW_MS = 60_000
CLOSE_MARK_MS = 15 * 60_000
MIN_MARK_COVERAGE = 0.95
FOLLOW_THROUGH_R = 0.25
MARKET_REASONS = {"no_contract_passed", "no_vertical_passed", "debit_exceeds_width"}   # may pass a few minutes later
# Entry checks that fail because of the recording, not because of the market. They count as missing data.
DATA_CODES = {"stale_quote", "stale_receipt", "delayed_quote", "delayed_feed", "missing_quote_time", "quote_time_in_future", "missing_spot_time",
              "spot_option_desync", "crossed_quote", "missing_bid_size", "missing_ask_size", "missing_volume", "missing_open_interest"}
CHANGED = "The dataset changed while the replay ran. Run it again."
MULTIPLIER = risk.OPTION_MULTIPLIER
SEC_FEE_PER_MILLION = 27.80             # sells
REGULATORY_PER_CONTRACT = 0.03          # ORF, OCC and TAF, each leg and side
MAX_LISTED = 500
WARMUP_BARS, MIN_BARS = 260, 25
_SYMBOL = r"^[A-Z]{1,6}$"

_active: set[str] = set()
_lock = threading.Lock()


# ------------------------------------------------------------------------------------------- request

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Signal(_Strict):
    symbol: Annotated[str, Field(pattern=_SYMBOL)]
    direction: Literal["up", "down"]
    decided_at: AwareDatetime
    exit_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _order(self):
        if self.exit_at and self.exit_at <= self.decided_at:
            raise ValueError("exit_at must be after decided_at.")
        return self


class SubmittedSignals(_Strict):
    kind: Literal["submitted"]
    items: Annotated[list[Signal], Field(min_length=1, max_length=500)]


class CachedSignals(_Strict):
    """A registered strategy evaluated on the cached underlying candles, one completed candle at a time."""
    kind: Literal["cached"]
    symbols: Annotated[list[Annotated[str, Field(pattern=_SYMBOL)]], Field(min_length=1, max_length=20)]
    strategy: Annotated[str, Field(min_length=1, max_length=80)]
    params: Annotated[dict[str, bool | int | float | str], Field(max_length=20)] = {}
    interval: Literal["5m", "15m", "30m", "1h", "1d"] = "1d"


class LabSignals(_Strict):
    kind: Literal["lab_run"]
    run_id: Annotated[str, Field(min_length=4, max_length=64)]


class ReplayRequest(_Strict):
    """Costs can only be raised above their defaults, so no request can make friction disappear."""
    profile_id: UUID
    name: Annotated[str, Field(min_length=1, max_length=120)]
    dataset_id: Annotated[str, Field(min_length=1, max_length=64)] = oh.SCHWAB
    start_date: date
    end_date: date
    signals: Annotated[SubmittedSignals | CachedSignals | LabSignals, Field(discriminator="kind")]
    structure: Literal["single", "vertical", "single_then_vertical"] = "single_then_vertical"
    starting_equity: Annotated[float, Field(ge=1_000, le=100_000_000, allow_inf_nan=False)] = 100_000
    risk_pct: Annotated[float, Field(ge=0.001, le=0.05, allow_inf_nan=False)] = 0.02
    risk_basis: Literal["full_premium", "stop"] = "full_premium"
    max_position_pct: Annotated[float, Field(ge=0.01, le=0.5, allow_inf_nan=False)] = 0.25
    max_positions: Annotated[int, Field(ge=1, le=20)] = 6
    max_contracts: Annotated[int, Field(ge=1, le=200)] = 20
    partial_exits: bool = True
    follow_signal_exit: bool = True
    confirm_entry: bool = False
    entry_window_minutes: Annotated[int, Field(ge=0, le=390)] = 30       # how long a signal may wait for a tradable contract
    follow_through_sessions: Annotated[int, Field(ge=0, le=20)] = 0
    commission_per_contract: Annotated[float, Field(ge=0.65, le=10, allow_inf_nan=False)] = 0.65
    slippage_per_share: Annotated[float, Field(ge=0.01, le=1, allow_inf_nan=False)] = 0.01

    @field_validator("end_date")
    @classmethod
    def _past(cls, value):
        if value > datetime.now(EASTERN).date():
            raise ValueError("end_date is in the future.")
        return value

    @model_validator(mode="after")
    def _range(self):
        if self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date.")
        if (self.end_date - self.start_date).days > 3_700:
            raise ValueError("Replay at most ten years at once.")
        return self


_SOURCE_KEYS = ("profile_id", "name", "dataset_id", "start_date", "end_date", "signals")


# ------------------------------------------------------------------------------------------- signals

def lab_runs(db_path, profile_id: str, *, limit: int = 100) -> list[dict]:
    """This profile's finished Lab runs that have entries to replay."""
    with oh.reader(db_path) as connection:
        rows = connection.execute(
            """SELECT r.id, e.name, r.variant, e.mode AS engine, e.interval, r.start_date, r.end_date, r.total_trades, e.created_at
               FROM sim_experiments e JOIN sim_runs r ON r.experiment_id=e.id
               WHERE e.profile_id=? AND e.status IN ('completed', 'cancelled') AND r.total_trades>0
               ORDER BY e.created_at DESC, r.start_date LIMIT ?""", (profile_id, limit)).fetchall()
    return [dict(r, direction_basis="recomputed" if r["engine"] == "options_sim" else "recorded") for r in rows]


def _from_lab(db_path, profile_id: str, run_id: str) -> dict:
    """Entry times of one Lab run. Another profile's run and an unknown run get the same answer. Lab prices, results and
    window-end closes are left behind: only when a signal existed, and when it ended, is carried over."""
    with oh.reader(db_path) as connection:
        run = connection.execute(
            """SELECT r.variant, e.mode, e.interval, e.config_json, r.symbols_json FROM sim_runs r JOIN sim_experiments e ON e.id=r.experiment_id
               WHERE r.id=? AND e.profile_id=?""", (run_id, profile_id)).fetchone()
        if run is None:
            raise OptionHistoryError("Lab run not found.", 404)
        rows = connection.execute(
            """SELECT symbol, instrument, side, entry_time, MAX(CASE WHEN is_trim=0 AND exit_reason<>'window_end' THEN exit_time END) AS exit_time
               FROM sim_trades WHERE run_id=? GROUP BY symbol, entry_time ORDER BY entry_time, symbol LIMIT ?""",
            (run_id, MAX_SIGNALS + 1)).fetchall()
    if not rows:
        raise OptionHistoryError("This Lab run has no entries to replay.")
    if len(rows) > MAX_SIGNALS:
        raise OptionHistoryError(f"Replay at most {MAX_SIGNALS:,} signals at once.")
    out = {"kind": "lab_run", "interval": run["interval"], "items": [], "symbols": json.loads(run["symbols_json"] or "[]")}
    options = any(r["instrument"].startswith("option") for r in rows)
    if options:             # the Lab does not store whether a modeled option was a call or a put: ask its strategy again
        config = json.loads(run["config_json"])
        settings = dict(config.get("config") or {}, **((config.get("compare_config") or {}) if run["variant"] == "variant_b" else {}))
        out.update(strategy=str(settings.get("strategy") or "ema"), params=settings.get("strategy_params") or {})
    for r in rows:
        decided = _parse_ms(r["entry_time"])
        # A modeled option's exit came from a modeled price, so only a stock run's exits carry over.
        ended = _parse_ms(r["exit_time"]) if r["exit_time"] and not options else None
        out["items"].append(dict(symbol=r["symbol"], direction=0 if options else 1 if r["side"] == "long" else -1, decided_ms=decided,
                                 exit_ms=ended if ended and ended > decided else None))
    return out


def _parse_ms(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


def _spec_for(strategy, params):
    from . import signal_core
    try:
        name = signal_core.resolve_strategy(strategy)
        if name == "ai":
            raise ValueError("The AI-reviewed strategy cannot be replayed.")
        return signal_core.spec_for(name, params)
    except (ValueError, TypeError, KeyError) as error:
        raise OptionHistoryError(str(error)[:200]) from None


def _closed_bars(db_path, symbols, interval, start, end):
    """{symbol: ([close time in ms], [bar])} of cached candles. A candle exists for a decision only once it has closed."""
    from . import sim_lab
    out = {}
    for symbol, bars in sim_lab.load_bars_bundle(db_path, symbols, interval, start, end).items():
        closes = []
        for bar in bars:
            opened = datetime.fromisoformat(bar["timestamp"].replace("Z", "+00:00"))
            closed = session_bounds(opened.astimezone(EASTERN).date())[1]
            if interval != "1d":
                closed = min(closed, opened + timedelta(minutes=INTERVAL_MINUTES.get(interval, 30)))
            closes.append(int(closed.timestamp() * 1000))
        out[symbol] = (closes, bars)
    return out


def _judge(spec, bars) -> tuple[int, bool]:
    """(direction, whether the strategy had enough candles to judge)."""
    from . import indicators
    if len(bars) < MIN_BARS:
        return 0, False
    out = indicators.evaluate_strategy(spec, bars)
    return int(out.get("signal") or 0), bool(out.get("ready"))


def _direction(spec, bars) -> int:
    return _judge(spec, bars)[0]


def _requested(spec) -> list[str]:
    """Every ticker the request covers, whether or not it gave a signal."""
    source = spec["signals"]
    return sorted({*source.get("symbols", ()), *(s["symbol"] for s in source.get("items", ()))})


def _candle_gaps(symbol, closes, interval, sessions) -> list[str]:
    """What is missing from the candles a strategy was to read. Without them a signal is silently absent."""
    if not closes:
        return [f"{symbol}: no cached {interval} candles."]
    expected = missing = 0
    first_gap = None
    for day in sessions:
        opened, closed = session_bounds(day)
        due = 1 if interval == "1d" else math.ceil((closed - opened).total_seconds() / 60 / INTERVAL_MINUTES.get(interval, 30))
        low, high = int(opened.timestamp() * 1000), int(closed.timestamp() * 1000)
        found = len(set(closes[bisect_right(closes, low):bisect_right(closes, high)]))
        expected, missing = expected + due, missing + max(0, due - found)
        if found < due and first_gap is None:
            first_gap = day
    return [f"{symbol}: {missing} of {expected} {interval} candles are missing, first on {first_gap}."] if missing else []


def _resolve_signals(db_path, spec, start, end, tick, errors=None) -> list[dict]:
    """The signals of the request. What could not be judged for lack of candles is added to ``errors``."""
    source, errors = spec["signals"], [] if errors is None else errors
    if source["kind"] == "submitted":
        return source["items"]
    if source["kind"] == "lab_run":
        if "strategy" not in source:
            return source["items"]
        rule, items = _spec_for(source["strategy"], source["params"]), []
        bars = _closed_bars(db_path, sorted({s["symbol"] for s in source["items"]}), source["interval"], start, end)
        for item in source["items"]:
            tick()
            closes, rows = bars.get(item["symbol"], ((), ()))
            known = bisect_right(closes, item["decided_ms"])
            items.append(dict(item, direction=_direction(rule, rows[max(0, known - WARMUP_BARS):known])))
        return items
    rule, items = _spec_for(source["strategy"], source["params"]), []
    first, last = (int(session_bounds(d)[i].timestamp() * 1000) for d, i in ((start, 0), (end, 1)))
    bars = _closed_bars(db_path, source["symbols"], source["interval"], start, end)
    if not any(symbol in bars for symbol in source["symbols"]):        # the loader adds SPY to every request
        raise OptionHistoryError("No cached candles for these symbols and this interval.")
    first_close = int(session_bounds(start)[1].timestamp() * 1000)
    for symbol in source["symbols"]:
        closes, rows = bars.get(symbol, ((), ()))
        errors += _candle_gaps(symbol, closes, source["interval"], oh.sessions_between(start, end))
        known = bisect_right(closes, first_close)
        if closes and not _judge(rule, rows[max(0, known - WARMUP_BARS):known])[1]:
            errors.append(f"{symbol}: too few earlier {source['interval']} candles for {source['strategy']}.")
        previous = None
        for index, closed in enumerate(closes):
            if closed > min(last, spec["now_ms"]):
                break
            if closed < first and not (index + 1 < len(closes) and closes[index + 1] >= first):
                continue            # one candle before the window tells a fresh trigger from one already on
            tick()
            direction = _direction(rule, rows[max(0, index + 1 - WARMUP_BARS):index + 1])
            if closed >= first and direction and direction != previous:
                items.append(dict(symbol=symbol, direction=direction, decided_ms=closed, exit_ms=None))
            previous = direction
    if len(items) > MAX_SIGNALS:
        raise OptionHistoryError(f"The strategy gave more than {MAX_SIGNALS:,} signals. Shorten the range or use fewer symbols.")
    return items


def _deadline(decided_ms: int) -> int:
    """The latest capture that still answers this signal. Outside the session, and in its last slot, it is for the next open."""
    now = moment(decided_ms)
    slot = oh.slot_at(now)
    if slot and slot[0] + oh.SLOT < slot[2]:
        return decided_ms + WAIT_SLOTS * SLOT_MS
    day = now.astimezone(EASTERN).date()
    for offset in range(15):
        bounds = session_bounds(day + timedelta(days=offset))
        if bounds and bounds[0] > now:
            return int(bounds[0].timestamp() * 1000) + WAIT_SLOTS * SLOT_MS
    return decided_ms


# ------------------------------------------------------------------------------------------- engine

class _Replay:
    def __init__(self, connection, spec, sessions, tick):
        self.db, self.spec, self.cfg, self.sessions, self.tick = connection, spec, spec["config"], sessions, tick
        self.cash = float(self.cfg["starting_equity"])
        self.positions, self.entries, self.waiting, self.ids = {}, {}, {}, {}
        self.trades, self.rejected, self.reasons, self.errors = [], [], Counter(), []
        self.legs_drag = {k: Counter() for k in ("long_entry", "short_entry", "long_exit", "short_exit")}
        self.curve, self.daily, self.held = [], [], {}
        self.slots_expected = self.slots_marked = self.blocked_exits = self.accepted = 0
        self.vols, self.daily_bars = {}, {}
        self.sequence = 0

    # ----- quotes

    def quotes(self, snap, codes=None) -> dict:
        """The quotes of exactly this snapshot. SQLite can give a deleted snapshot's id to a new one, also to another profile's,
        so the same statement that reads the quotes checks that the id still names what was listed."""
        sql, args = """SELECT c.code AS symbol, c.underlying, c.expiry, c.kind, c.strike, q.* FROM option_history_snapshots s
                       LEFT JOIN option_history_quotes q ON q.snapshot_id=s.id""", []
        if codes:
            for code in codes:
                if code not in self.ids:
                    self.ids[code] = self.db.execute("SELECT id FROM option_history_contracts WHERE code=?", (code,)).fetchone()[0]
            sql += f" AND q.contract_id IN ({','.join('?' * len(codes))})"
            args += [self.ids[code] for code in codes]
        sql += """ LEFT JOIN option_history_contracts c ON c.id=q.contract_id
                   WHERE s.id=? AND s.dataset_id=? AND s.underlying=? AND s.slot_ms=? AND s.captured_ms=? AND s.quotes=?"""
        rows = self.db.execute(sql, (*args, snap["id"], self.spec["dataset_id"], snap["underlying"], snap["slot_ms"], snap["captured_ms"],
                                     snap["quotes"])).fetchall()
        if not rows:
            raise OptionHistoryError(CHANGED, 409)
        return {r["symbol"]: dict(r, imp_vol=r["iv"]) for r in rows if r["symbol"]}

    @staticmethod
    def spot(snap) -> float:
        bid, ask = snap["spot_bid"], snap["spot_ask"]
        return (bid + ask) / 2 if bid and ask and ask >= bid else snap["spot"]

    def exit_quote(self, pos, snap):
        """Executable closing value per share, mid and size from one snapshot, or None when the quotes are not good enough to be
        evidence. A position nobody bids for has size 0 and a price of 0 or less: a mark, but not a sale."""
        rows = self.quotes(snap, pos["codes"])
        if len(rows) < len(pos["codes"]):
            return None
        legs = [rows[code] for code in pos["codes"]]
        if any(q["ask"] <= 0 or q["ask"] < q["bid"] or snap["captured_ms"] - q["quote_time_ms"] > EXIT_QUOTE_AGE_MS
               or abs(q["quote_time_ms"] - snap["spot_time_ms"]) > EXIT_SPOT_SKEW_MS for q in legs):
            return None
        long = legs[0]
        if len(legs) == 1:
            size = int(long["bid_size"] or 0) if long["bid"] > 0 else 0
            if long["bid"] > 0 and size <= 0:
                return None
            return dict(price=long["bid"], mid=(long["bid"] + long["ask"]) / 2, size=size, legs=legs)
        short = legs[1]
        if abs(long["quote_time_ms"] - short["quote_time_ms"]) > EXIT_LEG_SKEW_MS:
            return None
        price, size = long["bid"] - short["ask"], int(min(long["bid_size"] or 0, short["ask_size"] or 0))
        if price > abs(pos["strikes"][0] - pos["strikes"][1]) + 1e-9:       # no vertical is worth more than its width
            self.error(f"{snap['underlying']} {iso(snap['captured_ms'])[:10]}: the quotes of a vertical add up to more than its width.")
            return None
        if price > 0 and size <= 0:
            return None
        return dict(price=price, mid=(long["bid"] + long["ask"] - short["bid"] - short["ask"]) / 2, size=size if price > 0 else 0, legs=legs)

    # ----- money

    def equity(self) -> float:
        return self.cash + sum(max(0.0, p["mark"]) * MULTIPLIER * p["quantity"] for p in self.positions.values())

    def fees(self, quantity, sell_notional, legs) -> float:
        return quantity * legs * (self.cfg["commission_per_contract"] + REGULATORY_PER_CONTRACT) + sell_notional * SEC_FEE_PER_MILLION / 1e6

    def drag(self, role, q, quantity, selling):
        """The cost of one filled leg against its own mid."""
        fees = self.fees(quantity, q["bid"] * MULTIPLIER * quantity if selling else 0, 1)
        row = dict(spread=(q["ask"] - q["bid"]) / 2 * MULTIPLIER * quantity, slippage=self.cfg["slippage_per_share"] * MULTIPLIER * quantity,
                   fees=fees, contracts=quantity)
        self.legs_drag[role].update(row)
        return dict(role=role, code=q["symbol"], bid=q["bid"], ask=q["ask"], bid_size=q["bid_size"], ask_size=q["ask_size"],
                    quote_at=iso(q["quote_time_ms"]), **{k: round(v, 2) for k, v in row.items()})

    # ----- the Lab's model, for comparison only

    def volatility(self, symbol, day, fallback):
        """Realized volatility of closes before ``day``, as the Lab models it. Falls back to the entry quote's own IV."""
        key = (symbol, day)
        if key not in self.vols:
            from .sim_lab import _realized_vol_causal
            closes = [c for d, c in self.daily_bars.get(symbol, ()) if d < day][-60:]
            self.vols[key] = (_realized_vol_causal(closes), "realized") if len(closes) >= 21 else None
        return self.vols[key] or (fallback or 0.28, "entry_iv")

    @staticmethod
    def theory(pos, spot, day) -> float:
        from .sim_lab import bs_option_price
        years = max(0.001, (date.fromisoformat(pos["expiry"]) - day).days / 365)
        value = bs_option_price(spot, pos["strikes"][0], years, pos["vol"], kind=pos["kind"])[0]
        if len(pos["strikes"]) == 2:
            value -= bs_option_price(spot, pos["strikes"][1], years, pos["vol"], kind=pos["kind"])[0]
        return max(0.01, value)

    # ----- rejections

    def error(self, text):
        if text not in self.errors:
            self.errors.append(text)

    def reject(self, sig, reason, at_ms=None, detail=None, *, coverage=False):
        self.reasons[reason] += 1
        if len(self.rejected) < MAX_LISTED:
            self.rejected.append(dict(symbol=sig["symbol"], direction={1: "up", -1: "down"}.get(sig["direction"]),
                                      decided_at=iso(sig["decided_ms"]), at=iso(at_ms), reason=reason, detail=detail))
        if coverage:
            self.error(f"{sig['symbol']} {iso(sig['decided_ms'])[:10]}: no usable snapshot ({reason}).")

    def ended(self, sig, at) -> bool:
        """The signal is over before anything was bought for it."""
        return bool(self.cfg["follow_signal_exit"] and sig["exit_ms"] is not None and at >= sig["exit_ms"])

    # ----- entries

    def size_single(self, q, price, now, cash):
        full = self.cfg["risk_basis"] == "full_premium"
        out = option_strategy.size_and_plan(
            q, price, self.equity(), risk_pct=self.cfg["risk_pct"], now=now, buying_power=max(0.0, cash), max_contracts=self.cfg["max_contracts"],
            max_position_pct=self.cfg["max_position_pct"], exits=option_strategy.EXPERIMENTAL_EXIT_DEFAULTS, expiry_cutoff_mode="day_before",
            multi_day_options_sleeve=full)
        plan = out.get("exit_plan")
        if plan is not None:
            levels = option_strategy.OPTION_SCALE_OUT_DEFAULTS["standard"] if self.cfg["partial_exits"] else ()
            out["exit_plan"] = replace(plan, scale_out=levels)
        return out

    def size_vertical(self, spread, debit, now, cash):
        """The app's own spread plan, moved to the debit that was really paid."""
        base = spread["exit_plan"]
        stop_pct = 1 - base.stop_loss / base.entry_price
        reach = (base.take_profit - base.entry_price) / (spread["width"] - base.entry_price)
        plan = risk.build_exit_plan(
            debit, stop_pct=stop_pct, take_profit=debit + reach * (spread["width"] - debit), expiry=spread["expiry"], now=now,
            trail_pct=base.trail_distance / base.entry_price if base.trail_distance else None, time_cutoff=base.time_cutoff)
        distance = debit if self.cfg["risk_basis"] == "full_premium" else debit * stop_pct
        sized = risk.size_entry(self.equity(), self.cfg["risk_pct"], distance, price=debit, cash=max(0.0, cash), slippage=0.02,
                                multiplier=MULTIPLIER, max_position_pct=self.cfg["max_position_pct"], max_quantity=self.cfg["max_contracts"])
        return dict(quantity=sized["quantity"], sizing=sized, exit_plan=replace(plan, scale_out=base.scale_out if self.cfg["partial_exits"] else ()))

    def free_cash(self):
        return self.cash - sum(e["reserved"] for e in self.entries.values())

    def decide(self, snap, sig):
        """Choose, size and queue one order using this snapshot only. 
        Returns None, or (reason, detail, try again later, whether bad quotes and not the market were in the way)."""
        symbol, at = snap["underlying"], snap["captured_ms"]
        if len(self.positions) + len(self.entries) >= self.cfg["max_positions"]:
            return "max_positions", None, False, False
        now, kind = moment(at), "CALL" if sig["direction"] > 0 else "PUT"
        rows = self.quotes(snap)
        contracts, spot = list(rows.values()), self.spot(snap)
        slip, failures, spoiled = self.cfg["slippage_per_share"], [], False
        structures = {"single": ("single",), "vertical": ("vertical",)}.get(self.cfg["structure"], ("single", "vertical"))
        for structure in structures:
            if structure == "single":
                q, codes = oh.pick_single(contracts, kind, spot, snap["spot_time_ms"], now)
                if q is None:
                    counts = Counter(c for reasons in codes.values() for c in reasons)
                    spoiled = spoiled or any(set(reasons) <= DATA_CODES for reasons in codes.values())
                    failures.append(("no_contract_passed", ", ".join(c for c, _ in counts.most_common(4)) or "no candidates"))
                    continue
                legs, spread, price = [q], None, q["ask"] + slip
                sized = self.size_single(q, price, now, self.free_cash())
            else:
                spread = oh.pick_vertical(contracts, kind, spot, snap["spot_time_ms"], now)
                if spread is None:
                    spoiled = spoiled or any(q["kind"] == kind and self.spoiled(q, snap, now) for q in contracts)
                    failures.append(("no_vertical_passed", None))
                    continue
                legs = [rows[spread["long_leg"]], rows[spread["short_leg"]]]
                price = legs[0]["ask"] - legs[1]["bid"] + 2 * slip
                if not 0 < price < spread["width"]:
                    failures.append(("debit_exceeds_width", None))
                    continue
                sized = self.size_vertical(spread, price, now, self.free_cash())
            if sized["quantity"] <= 0:
                limit = sized["sizing"].get("limited_by")
                failures.append(({"cash": "insufficient_cash", "risk": "risk_budget", "notional": "position_cap"}.get(limit, "not_sizable"),
                                 f"{structure}: one contract costs ${price * MULTIPLIER:,.2f}"))
                continue
            limit = price * (1 + MAX_CHASE)
            quantity = sized["quantity"]
            self.entries[symbol] = dict(
                sig=sig, at=at, slot=snap["slot_ms"], session=snap["session"], kind=kind, codes=[q["symbol"] for q in legs], legs=legs, spread=spread, spot=spot,
                quantity=quantity, price=price, limit=limit, reserved=quantity * limit * MULTIPLIER + self.fees(quantity, 0, len(legs)))
            return None
        reason, detail = failures[-1] if len(failures) == 1 else (failures[0][0], "; ".join(f"{r}{f' ({d})' if d else ''}" for r, d in failures))
        return reason, detail, any(r in MARKET_REASONS for r, _ in failures), spoiled

    @staticmethod
    def spoiled(q, snap, now) -> bool:
        """Only the recording stands in the way of this contract."""
        codes = risk.entry_gates(q, now=now, spot_time_ms=snap["spot_time_ms"]).codes
        return bool(codes) and set(codes) <= DATA_CODES

    def attempt(self, snap, sig, before=None):
        """Decide now. When only the market's quality stands in the way, look again at later snapshots of the entry window.
        ``before`` is what an earlier snapshot of the window said: (signal, reason, time, detail, bad data, slot)."""
        at, slot = snap["captured_ms"], snap["slot_ms"]
        until = _deadline(sig["decided_ms"]) - WAIT_SLOTS * SLOT_MS + self.cfg["entry_window_minutes"] * 60_000
        if self.ended(sig, at):
            return self.reject(sig, "signal_ended", at, coverage=bool(before and before[4]))
        if before and at > until:
            if slot - before[5] > SLOT_MS:              # a snapshot that was due inside the window is not there
                return self.reject(sig, "entry_window_missed", at, before[3], coverage=True)
            return self.reject(sig, before[1], before[2], before[3], coverage=before[4])
        failure = self.decide(snap, sig)
        if failure is None:
            return
        reason, detail, again, spoiled = failure
        spoiled = spoiled or bool(before and before[4])
        if again and at + SLOT_MS <= until:
            self.waiting[sig["symbol"]] = (sig, reason, at, detail, spoiled, slot)
        else:
            self.reject(sig, reason, at, detail, coverage=spoiled)

    def fill_entry(self, snap):
        """Fill a queued order on this later snapshot, whole contracts only, both legs or none."""
        order = self.entries.pop(snap["underlying"])
        sig, at = order["sig"], snap["captured_ms"]
        if snap["session"] != order["session"] or snap["slot_ms"] - order["slot"] > WAIT_SLOTS * SLOT_MS:
            return self.expire(order)
        if self.ended(sig, at):
            return self.reject(sig, "signal_ended", at)
        rows = self.quotes(snap, order["codes"])
        if len(rows) < len(order["codes"]):
            return self.reject(sig, "leg_quote_missing", at, coverage=True)
        legs, now, slip = [rows[c] for c in order["codes"]], moment(at), self.cfg["slippage_per_share"]
        codes = sorted({c for q in legs for c in risk.entry_gates(q, now=now, spot_time_ms=snap["spot_time_ms"]).codes})
        if codes:
            return self.reject(sig, "fill_gate_failed", at, ", ".join(codes), coverage=bool(DATA_CODES.intersection(codes)))
        if len(legs) == 2 and abs(legs[0]["quote_time_ms"] - legs[1]["quote_time_ms"]) > ENTRY_LEG_SKEW_MS:
            return self.reject(sig, "legs_not_synchronized", at, coverage=True)
        strikes = [q["strike"] for q in legs]
        closing = self.exit_quote(dict(codes=order["codes"], strikes=strikes), snap)
        if closing is None:
            return self.reject(sig, "fill_gate_failed", at, "no executable closing side", coverage=True)
        spot = self.spot(snap)
        if self.cfg["confirm_entry"] and (spot - order["spot"]) * sig["direction"] < 0:
            return self.reject(sig, "not_confirmed", at, "The underlying moved against the signal before the fill.")
        spread = order["spread"]
        price = legs[0]["ask"] + slip if spread is None else legs[0]["ask"] - legs[1]["bid"] + 2 * slip
        if price > order["limit"]:
            return self.reject(sig, "price_moved", at, f"{price:.2f} is above the limit of {order['limit']:.2f}.")
        if spread is not None and not 0 < price < spread["width"]:
            return self.reject(sig, "debit_exceeds_width", at)
        if spread is None:       # the contract was selected on the decision quote's delta
            sized = self.size_single({**legs[0], "delta": order["legs"][0]["delta"]}, price, now, self.free_cash())
        else:
            sized = self.size_vertical(spread, price, now, self.free_cash())
        displayed = int(min([legs[0]["ask_size"] or 0] + [q["bid_size"] or 0 for q in legs[1:]]))
        quantity = min(order["quantity"], sized["quantity"], displayed)
        sold = legs[1]["bid"] * MULTIPLIER if len(legs) == 2 else 0
        while quantity > 0 and price * MULTIPLIER * quantity + self.fees(quantity, sold * quantity, len(legs)) > self.free_cash():
            quantity -= 1
        if quantity <= 0:
            return self.reject(sig, "insufficient_size" if displayed <= 0 else "insufficient_cash", at)
        fees = self.fees(quantity, sold * quantity, len(legs))
        self.cash -= price * MULTIPLIER * quantity + fees
        self.accepted += 1
        self.sequence += 1
        day = date.fromisoformat(snap["session"])
        vol, basis = self.volatility(snap["underlying"], day, legs[0]["imp_vol"])
        pos = dict(
            id=self.sequence, symbol=snap["underlying"], structure="single" if spread is None else spread["structure"], kind=order["kind"],
            codes=order["codes"], strikes=strikes, expiry=legs[0]["expiry"], plan=sized["exit_plan"], quantity=quantity,
            original=quantity, requested=order["quantity"], entry=price, entry_ms=at, entry_slot=snap["slot_ms"], entry_fees=fees, high=price, low=price,
            exit=None, exit_ms=sig["exit_ms"] if self.cfg["follow_signal_exit"] else None, sessions=0, first_session_mfe=None, entry_spot=spot,
            decided_ms=sig["decided_ms"], decision_ms=order["at"], vol=vol, vol_basis=basis, marks=[], marked=0, last_ms=at,
            legs=[self.drag("long_entry", legs[0], quantity, False)] + [self.drag("short_entry", q, quantity, True) for q in legs[1:]])
        pos["mid_entry"] = sum((q["bid"] + q["ask"]) / 2 * (1 if i == 0 else -1) for i, q in enumerate(legs))
        model = self.theory(pos, spot, day)
        pos["theory_mid"], pos["theory_entry"] = model, model + max(0.02, model * 0.03) / 2
        pos.update(mark=closing["price"], size=closing["size"], mid=closing["mid"], spot=spot, low=min(price, closing["price"]))
        self.positions[snap["underlying"]] = self.held[pos["id"]] = pos

    def expire(self, order):
        """A day order that never met another snapshot: a gap in the data unless the session ended first."""
        close = int(session_bounds(date.fromisoformat(order["session"]))[1].timestamp() * 1000)
        due = order["slot"] + SLOT_MS < close
        self.reject(order["sig"], "no_quotes_at_fill" if due else "day_order_expired", order["at"], coverage=due)

    # ----- exits

    def close(self, pos, quantity, price, at, reason, spot, day, legs=(), trim=False, sold=0.0):
        """Book one closing fill of whole contracts. ``price`` is net of slippage, per share."""
        fees = self.fees(quantity, sold * MULTIPLIER * quantity, len(legs)) if legs else 0.0
        self.cash += price * MULTIPLIER * quantity - fees
        pos["quantity"] -= quantity
        entry_fees = pos["entry_fees"] * quantity / pos["original"]
        pnl = (price - pos["entry"]) * MULTIPLIER * quantity - fees - entry_fees
        r = max(0.01, pos["entry"] - pos["plan"].stop_loss)
        model = self.theory(pos, spot, day)
        model_exit = max(0.0, model - max(0.01, model * 0.015))
        self.trades.append(dict(
            position=pos["id"], symbol=pos["symbol"], structure=pos["structure"], kind=pos["kind"], contracts=pos["codes"], expiry=pos["expiry"],
            quantity=quantity, is_trim=trim, exit_reason=reason, entry_at=iso(pos["entry_ms"]), exit_at=iso(at), entry_price=round(pos["entry"], 4),
            exit_price=round(price, 4), fees=round(fees + entry_fees, 2), realized_pnl=round(pnl, 2), r_multiple=round((price - pos["entry"]) / r, 3),
            exit_legs=[self.drag("long_exit" if i == 0 else "short_exit", q, quantity, i == 0) for i, q in enumerate(legs)],
            theoretical=dict(entry_price=round(pos["theory_entry"], 4), exit_price=round(model_exit, 4),
                             pnl=round((model_exit - pos["theory_entry"]) * MULTIPLIER * quantity, 2))))
        if pos["quantity"] <= 0:
            del self.positions[pos["symbol"]]

    @staticmethod
    def mfe(pos) -> float:
        return (pos["high"] - pos["entry"]) / max(0.01, pos["entry"] - pos["plan"].stop_loss)

    def tally(self, pos, day, through_ms):
        """Count the marks this position should have had today, up to its exit or the close."""
        opened = int(session_bounds(day)[0].timestamp() * 1000)
        expected = max(0, (through_ms - max(opened, pos["entry_slot"] + SLOT_MS)) // SLOT_MS)
        missing = expected - pos["marked"]
        self.slots_expected += expected
        self.slots_marked += pos["marked"]
        if missing > max(1, expected * (1 - MIN_MARK_COVERAGE)):
            self.error(f"{pos['symbol']} {day}: {missing} of {expected} position marks are missing.")
        pos["marked"] = 0
        if pos["first_session_mfe"] is None:
            pos["first_session_mfe"] = self.mfe(pos)

    def manage(self, pos, snap):
        """Fill what an earlier snapshot decided, then judge the rest on this one."""
        found = self.exit_quote(pos, snap)
        if found is None:
            return
        at, spot, day = snap["captured_ms"], self.spot(snap), date.fromisoformat(snap["session"])
        pos["marked"] += 1
        pos.update(mark=found["price"], size=found["size"], mid=found["mid"], spot=spot, last_ms=at, low=min(pos["low"], found["price"]))
        want = pos["exit"]
        if want:
            quantity = min(want["quantity"], pos["quantity"], found["size"])
            price = found["price"] - self.cfg["slippage_per_share"] * len(pos["codes"])
            if len(pos["codes"]) == 1 and found["price"] > 0:
                price = max(0.0, price)
            if quantity <= 0 or found["price"] <= 0 or price < 0:
                self.blocked_exits += 1
            else:
                self.close(pos, quantity, price, at, want["reason"], spot, day, found["legs"], want["trim"], sold=found["legs"][0]["bid"])
                want["quantity"] -= quantity
                if pos["quantity"] <= 0:
                    return self.tally(pos, day, snap["slot_ms"] + SLOT_MS)
                if want["quantity"] <= 0:
                    pos["exit"] = None
        value = max(found["price"], 0.0001)
        check = option_strategy.exit_check(pos["plan"], {"bid": value}, now=moment(at), high_water=pos["high"], quantity=pos["quantity"],
                                           original_quantity=pos["original"])
        pos["high"] = max(pos["high"], check["high_water"] or value)
        reason = check["reason"] if check["action"] == "exit" else None
        if reason is None and pos["exit_ms"] is not None and at >= pos["exit_ms"]:
            reason = "signal_exit"
        patience = self.cfg["follow_through_sessions"]
        if reason is None and patience and pos["sessions"] >= patience and self.mfe(pos) < FOLLOW_THROUGH_R:
            reason = "no_follow_through"
        if reason:
            if not pos["exit"] or pos["exit"]["trim"]:
                pos["exit"] = dict(reason=reason, quantity=pos["quantity"], trim=False)
        elif check["levels_done"] > pos["plan"].scaled_levels_done:
            pos["plan"] = replace(pos["plan"], scaled_levels_done=check["levels_done"])
            if check["action"] == "reduce" and (not pos["exit"] or pos["exit"]["trim"]):
                waiting = pos["exit"]["quantity"] if pos["exit"] else 0
                pos["exit"] = dict(reason="scale_out", quantity=min(pos["quantity"] - 1, waiting + check["reduce_quantity"]), trim=True)

    # ----- time

    def step(self, snap, queue):
        symbol, at = snap["underlying"], snap["captured_ms"]
        if symbol in self.positions:
            self.manage(self.positions[symbol], snap)
        if symbol in self.entries:
            self.fill_entry(snap)
        due = []
        while queue and queue[0]["decided_ms"] <= at:
            sig = queue.popleft()
            if at > _deadline(sig["decided_ms"]):
                self.reject(sig, "no_quotes_at_decision", at, coverage=True)
            else:
                due.append(sig)
        held_back = self.waiting.pop(symbol, None)
        for sig in ([held_back[0]] if held_back and due else []) + due[:-1]:
            self.reject(sig, "superseded", at)
        if due:
            sig, pos = due[-1], self.positions.get(symbol)
            if self.ended(sig, at):
                self.reject(sig, "signal_ended", at)
            elif sig["direction"] not in (1, -1):
                self.reject(sig, "direction_not_recoverable", at, coverage=True)
            elif pos and (pos["kind"] == "CALL") != (sig["direction"] > 0):
                if not pos["exit"] or pos["exit"]["trim"]:
                    pos["exit"] = dict(reason="opposite_signal", quantity=pos["quantity"], trim=False)
                self.reject(sig, "closes_opposite_position", at)
            elif pos or symbol in self.entries:
                self.reject(sig, "already_holding", at)
            else:
                self.attempt(snap, sig)
        elif held_back:
            self.attempt(snap, held_back[0], held_back)
        self.curve.append((at, self.equity()))

    def end_session(self, day):
        closed = int(session_bounds(day)[1].timestamp() * 1000)
        for symbol in list(self.entries):
            self.expire(self.entries.pop(symbol))
        for sig, reason, at, detail, spoiled, slot in self.waiting.values():
            # A signal waits only while another snapshot is due inside its window. When that one never came, the window was missed.
            missed = slot + SLOT_MS < closed
            self.reject(sig, "entry_window_missed" if missed else reason, at, detail, coverage=missed or spoiled)
        self.waiting.clear()
        for pos in list(self.positions.values()):
            self.tally(pos, day, closed)
            stale = pos["last_ms"] < closed - CLOSE_MARK_MS
            if stale:
                self.error(f"{pos['symbol']} {day}: the closing position mark is missing.")
            pos["sessions"] += 1
            pos["residual"] = pos["quantity"] if pos["mark"] <= 0 else max(0, pos["quantity"] - pos["size"])
            pos["marks"].append(dict(date=str(day), at=iso(pos["last_ms"]), stale=stale, quantity=pos["quantity"], exit_size=pos["size"], residual=pos["residual"],
                                     executable=round(pos["mark"], 4), mid=round(pos["mid"], 4), theoretical=round(self.theory(pos, pos["spot"], day), 4),
                                     spot=round(pos["spot"], 4)))
            if day.isoformat() >= pos["expiry"]:         # never sold: the premium is lost, and unless the market says so too, that is a guess
                # No bid is not proof: a wide market or a vertical's two spreads also net to nothing. The stock must be past the strike.
                outside = pos["spot"] <= pos["strikes"][0] if pos["kind"] == "CALL" else pos["spot"] >= pos["strikes"][0]
                worthless = not stale and pos["mark"] <= 0 and outside
                if not worthless:
                    self.error(f"{pos['symbol']} {pos['expiry']}: a position expired without an executable closing quote.")
                self.close(pos, pos["quantity"], 0.0, closed, "expired_worthless" if worthless else "expired_without_quote", pos["spot"], day)
        self.daily.append(dict(date=str(day), equity=self.equity()))
        if self.curve:
            self.curve[-1] = (self.curve[-1][0], self.equity())

    def run(self, signals):
        first, last = (int(session_bounds(self.sessions[i])[j].timestamp() * 1000) for i, j in ((0, 0), (-1, 1)))
        queues: dict[str, deque] = {}
        for sig in sorted(signals, key=lambda s: (s["decided_ms"], s["symbol"])):
            # A signal belongs here when it can be answered inside the window, so one from the close just before it counts.
            if first <= _deadline(sig["decided_ms"]) and sig["decided_ms"] < last:
                queues.setdefault(sig["symbol"], deque()).append(sig)
            else:
                self.reject(sig, "outside_range")
        for day in self.sessions:
            opened, closed = (int(b.timestamp() * 1000) for b in session_bounds(day))
            snaps = []
            for symbol in set(self.positions) | {s for s, q in queues.items() if q and q[0]["decided_ms"] < closed}:
                snaps += self.db.execute("""SELECT * FROM option_history_snapshots WHERE dataset_id=? AND underlying=? AND slot_ms>=? AND slot_ms<?""",
                                         (self.spec["dataset_id"], symbol, opened, closed)).fetchall()
            for snap in sorted(snaps, key=lambda s: (s["captured_ms"], s["underlying"])):
                self.tick()
                self.step(snap, queues.get(snap["underlying"], ()))
            self.end_session(day)
        for queue in queues.values():
            for sig in queue:
                late = _deadline(sig["decided_ms"]) > last      # its answer was due after the window
                self.reject(sig, "outside_range" if late else "no_quotes_at_decision", coverage=not late)
        for pos in self.positions.values():
            if pos["residual"]:
                self.error(f"{pos['symbol']} {self.sessions[-1]}: {pos['residual']} of {pos['quantity']} open contracts had no displayed buyer at the last mark.")

    # ----- the recording itself

    def fingerprint(self, symbols):
        """What the replay is about to read, or has read. It must be the same dataset of the same owner at both times."""
        if oh.dataset(self.db, self.spec["dataset_id"], self.spec["profile_id"]) is None:
            raise OptionHistoryError(CHANGED, 409)
        lo, hi = (int(session_bounds(self.sessions[i])[j].timestamp() * 1000) for i, j in ((0, 0), (-1, 1)))
        return [tuple(self.db.execute(
            """SELECT COUNT(*), COALESCE(SUM(quotes), 0), MIN(id), MAX(id), SUM(captured_ms) FROM option_history_snapshots
               WHERE dataset_id=? AND underlying=? AND slot_ms>=? AND slot_ms<?""", (self.spec["dataset_id"], symbol, lo, hi)).fetchone()) for symbol in symbols]

    def series_gaps(self, symbols) -> list[str]:
        """Every snapshot of every requested ticker has to be there: a ticker without quotes would otherwise just look quiet."""
        due, out = {str(d): oh.session_slots(d) for d in self.sessions}, []
        for symbol in symbols:
            lo, hi = (int(session_bounds(self.sessions[i])[j].timestamp() * 1000) for i, j in ((0, 0), (-1, 1)))
            held = dict(self.db.execute("""SELECT session, COUNT(*) FROM option_history_snapshots WHERE dataset_id=? AND underlying=? AND slot_ms>=? AND slot_ms<?
                                           AND quotes>0 GROUP BY session""", (self.spec["dataset_id"], symbol, lo, hi)).fetchall())
            short = {d: n - held.get(d, 0) for d, n in due.items() if held.get(d, 0) < n}
            if short:
                out.append(f"{symbol}: {sum(short.values())} of {sum(due.values())} snapshots are missing, first on {min(short)}.")
        return out


# ------------------------------------------------------------------------------------------- results

def _spy_rows(daily, bars, starting_equity, events, action_errors, benchmark):
    """Add dividend-reinvested and price-only SPY to the daily equity rows. A missing SPY session leaves its values empty."""
    errors, ledger = list(action_errors), None
    by_day = {str(d): b for d, b in bars}
    for index, row in enumerate(daily):
        bar = by_day.get(row["date"])
        if bar is None:
            errors.append(f"SPY {row['date']}: no cached daily candle.")
            row.update(spy_equity=None, spy_price_equity=None)
            continue
        if ledger is None:
            if index:
                row.update(spy_equity=None, spy_price_equity=None)
                continue
            ledger = benchmark.SpyLedger(starting_equity, float(bar["open"]))
        action = (events.get(row["date"]) or {}).get("SPY") or {}
        row["spy_equity"], row["spy_price_equity"] = ledger.mark(
            row["date"], float(bar["close"]), dividend=float(action.get("cash") or 0), split=float(action.get("split") or 1), final=True)
    return errors


def _sibling(name):
    from . import benchmark, corporate_actions
    return {"benchmark": benchmark, "corporate_actions": corporate_actions}[name]


def _compare(db_path, replay, bars, benchmark, load_actions, unfit):
    if benchmark is None:
        return None, ["The SPY comparison is unavailable."]
    days = [r["date"] for r in replay.daily]
    actions = None
    if load_actions is not None:
        try:
            actions = load_actions(db_path, ["SPY"], days[0], days[-1])
        except Exception as error:      # noqa: BLE001 - a broken source is a coverage error, not a failed replay
            log.warning("Corporate actions could not be read (%s).", type(error).__name__)
    if actions is None:
        actions = {"events": {}, "errors": ["SPY distributions are unavailable."]}
    errors = _spy_rows(replay.daily, bars.get("SPY", ()), replay.cfg["starting_equity"], actions.get("events") or {}, actions.get("errors") or (), benchmark)
    return benchmark.report(replay.daily, replay.cfg["starting_equity"], coverage_errors=[*replay.errors, *errors, *unfit], forward=False), errors


def _metrics(replay):
    start, end = replay.cfg["starting_equity"], replay.daily[-1]["equity"]
    by_position: dict[int, list] = {}
    for trade in replay.trades:
        by_position.setdefault(trade["position"], []).append(trade)
    closed = {k: v for k, v in by_position.items() if replay.held[k]["quantity"] <= 0}
    pnls = [sum(t["realized_pnl"] for t in rows) for rows in closed.values()]
    rs = [sum(t["r_multiple"] * t["quantity"] for t in rows) / sum(t["quantity"] for t in rows) for rows in closed.values()]
    won, lost = sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)
    costs = {k: sum(leg[k] for leg in replay.legs_drag.values()) for k in ("spread", "slippage", "fees")}
    total, net = sum(costs.values()), end - start
    ratios = daily_ratio_metrics([r["equity"] for r in replay.daily], start) if len(replay.daily) >= 5 else {}
    early = [p["first_session_mfe"] for p in replay.held.values() if p["first_session_mfe"] is not None]

    def rounded(value, digits=3):
        return round(value, digits) if value is not None and math.isfinite(value) else None
    return dict(
        starting_equity=round(start, 2), ending_equity=round(end, 2), net_pnl=round(net, 2), return_pct=round(net / start * 100, 4),
        positions=len(replay.held), closed_positions=len(closed), open_positions=len(replay.positions),
        win_rate=rounded(100 * sum(p > 0 for p in pnls) / len(pnls), 2) if pnls else None, profit_factor=rounded(won / lost) if lost else None,
        expectancy_r=rounded(sum(rs) / len(rs)) if rs else None, expectancy_usd=rounded(sum(pnls) / len(pnls), 2) if pnls else None,
        max_drawdown_pct=rounded(max_drawdown([start, *(e for _, e in replay.curve), end])[1]), sharpe=rounded(ratios.get("daily_sharpe")),
        sortino=rounded(ratios.get("daily_sortino")), partial_exits=sum(t["is_trim"] for t in replay.trades),
        total_costs=round(total, 2), cost_drag_pct=rounded(100 * total / abs(net + total), 2) if abs(net + total) > 1e-6 else None,
        costs={k: round(v, 2) for k, v in costs.items()},
        first_session_follow_through=dict(positions=len(early), median_mfe_r=rounded(median(early)) if early else None,
                                          reached_quarter_r_pct=rounded(100 * sum(m >= FOLLOW_THROUGH_R for m in early) / len(early), 1) if early else None))


def _position_view(pos, trades):
    r = max(0.01, pos["entry"] - pos["plan"].stop_loss)
    return dict(
        id=pos["id"], symbol=pos["symbol"], structure=pos["structure"], kind=pos["kind"], contracts=pos["codes"], strikes=pos["strikes"], expiry=pos["expiry"],
        decided_at=iso(pos["decided_ms"]), selected_at=iso(pos["decision_ms"]), entry_at=iso(pos["entry_ms"]), requested=pos["requested"], filled=pos["original"],
        open_quantity=pos["quantity"], entry_price=round(pos["entry"], 4), entry_mid=round(pos["mid_entry"], 4), theoretical_entry=round(pos["theory_entry"], 4),
        theoretical_mid=round(pos["theory_mid"], 4), volatility=round(pos["vol"], 4), volatility_basis=pos["vol_basis"], entry_legs=pos["legs"],
        stop=round(pos["plan"].stop_loss, 4), target=pos["plan"].take_profit, time_cutoff=pos["plan"].time_cutoff.isoformat(),
        mfe_r=round(_Replay.mfe(pos), 3), mae_r=round((pos["entry"] - pos["low"]) / r, 3),
        realized_pnl=round(sum(t["realized_pnl"] for t in trades), 2),
        unrealized_pnl=round((max(0.0, pos["mark"]) - pos["entry"]) * MULTIPLIER * pos["quantity"], 2) if pos["quantity"] > 0 else 0.0, marks=pos["marks"])


def _unfit(spec, replay) -> list[str]:
    """Why a replay cannot be evidence even when every quote is there."""
    out = []
    if spec["signals"]["kind"] == "submitted":
        out.append("Submitted signals are chosen by hand, not by a repeatable rule.")
    if not any(trade["exit_legs"] for trade in replay.trades):
        out.append("No position was both opened and closed at recorded quotes.")
    return out


def run_replay(db_path, spec: dict, *, benchmark=None, load_actions=None) -> dict:
    """The whole replay as a pure read. ``spec`` comes from ``build_spec``; the last two arguments are for tests."""
    began = time.monotonic()

    def tick():
        if time.monotonic() - began > MAX_SECONDS:
            raise OptionHistoryError("The replay took too long. Use a shorter range or fewer symbols.")
    now = moment(spec["now_ms"])
    sessions = [d for d in oh.sessions_between(date.fromisoformat(spec["start_date"]), date.fromisoformat(spec["end_date"]))
                if session_bounds(d)[1] <= now]
    if not sessions:
        raise OptionHistoryError("The range has no completed trading session.")
    missing: list[str] = []
    signals = _resolve_signals(db_path, spec, sessions[0], sessions[-1], tick, missing)
    requested = _requested(spec)
    symbols = sorted({s["symbol"] for s in signals})
    daily = {symbol: [(moment(c).astimezone(EASTERN).date(), b) for c, b in zip(*rows)]
             for symbol, rows in _closed_bars(db_path, [*symbols, "SPY"], "1d", sessions[0], sessions[-1]).items()}
    with oh.reader(db_path) as connection:
        replay = _Replay(connection, spec, sessions, tick)
        replay.daily_bars = {symbol: [(d, float(b["close"])) for d, b in rows] for symbol, rows in daily.items()}
        before = replay.fingerprint(requested)
        missing += replay.series_gaps(requested)
        replay.run(signals)
        if replay.fingerprint(requested) != before:
            raise OptionHistoryError(CHANGED, 409)
    for text in missing:
        replay.error(text)
    unfit = _unfit(spec, replay)
    actions = _sibling("corporate_actions") if load_actions is None else None
    if actions is not None:                 # a profile's own imported distributions count too
        load_actions = partial(actions.load_actions, profile_id=spec["profile_id"])
    report, compare_errors = _compare(db_path, replay, daily, benchmark or _sibling("benchmark"),
                                      load_actions, unfit)
    blockers = [*replay.errors, *compare_errors]
    by_position: dict[int, list] = {}
    for trade in replay.trades:
        by_position.setdefault(trade["position"], []).append(trade)
    actual = sum(t["realized_pnl"] for t in replay.trades)
    theory = sum(t["theoretical"]["pnl"] for t in replay.trades)
    mids = [100 * (p["theory_mid"] / p["mid_entry"] - 1) for p in replay.held.values() if p["mid_entry"] > 0]
    points = replay.curve
    if len(points) > 400:
        points = [points[round(i * (len(points) - 1) / 399)] for i in range(400)]
    coverage_ok = not blockers
    return dict(
        evidence=dict(kind="executable_quotes", source=spec["source"], modeled=False, coverage_complete=coverage_ok,
                      qualifies=coverage_ok and not unfit and bool(report) and report.get("status") == "meets_targets", scope="research_screen",
                      automatic_promotion=False, promotion_ready=False, disqualifiers=unfit, blockers=blockers[:100], blocker_count=len(blockers)),
        range=dict(start_date=str(sessions[0]), end_date=str(sessions[-1]), sessions=len(sessions)),
        signals=dict(source=spec["signals"]["kind"], total=len(signals), filled=replay.accepted, rejected=sum(replay.reasons.values()),
                     rejected_by_reason=dict(replay.reasons.most_common())),
        coverage=dict(position_slots_expected=replay.slots_expected, position_slots_marked=replay.slots_marked,
                      position_mark_pct=round(100 * replay.slots_marked / replay.slots_expected, 2) if replay.slots_expected else None,
                      blocked_exit_attempts=replay.blocked_exits, residual_contracts=sum(p["residual"] for p in replay.positions.values())),
        metrics=_metrics(replay),
        cost_by_leg={role: {k: round(row[k], 2) for k in ("contracts", "spread", "slippage", "fees")} for role, row in replay.legs_drag.items()},
        comparison=dict(basis="Closed contracts only. Theory uses the Lab's Black-Scholes model and friction at the same fill times.",
                        actual_net_pnl=round(actual, 2), theoretical_net_pnl=round(theory, 2), model_overstatement=round(theory - actual, 2),
                        median_entry_model_error_pct=round(median(mids), 2) if mids else None, theoretical_qualifies=False),
        benchmark=report, daily=[dict(r, equity=round(r["equity"], 2)) for r in replay.daily],
        curve=[dict(t=iso(t), equity=round(e, 2)) for t, e in points],
        positions=[_position_view(p, by_position.get(p["id"], ())) for p in list(replay.held.values())[:MAX_LISTED]],
        trades=replay.trades[:MAX_LISTED * 4], rejections=replay.rejected)


# ------------------------------------------------------------------------------------------- jobs

def build_spec(db_path, profile_id: str, request: ReplayRequest, *, now: datetime | None = None) -> dict:
    """Check ownership and freeze everything the worker needs. A Lab run id is used here and not kept."""
    now = now or datetime.now(UTC)
    with oh.reader(db_path) as connection:
        found = oh.dataset(connection, request.dataset_id, profile_id)
    if found is None:
        raise OptionHistoryError("Option dataset not found.", 404)
    source = request.signals
    now_ms = int(now.timestamp() * 1000)
    if isinstance(source, LabSignals):
        signals = _from_lab(db_path, profile_id, source.run_id)
    elif isinstance(source, CachedSignals):
        _spec_for(source.strategy, source.params)        # a wrong strategy or parameter fails before the job starts
        signals = dict(source.model_dump(), symbols=sorted(set(source.symbols)))
    else:
        signals = {"kind": "submitted", "items": [
            dict(symbol=s.symbol, direction=1 if s.direction == "up" else -1, decided_ms=int(s.decided_at.timestamp() * 1000),
                 exit_ms=int(s.exit_at.timestamp() * 1000) if s.exit_at else None) for s in source.items]}
        if any(s["decided_ms"] > now_ms for s in signals["items"]):
            raise OptionHistoryError("A signal cannot be decided in the future.")
    return dict(profile_id=profile_id, dataset_id=found["id"], source=found["source"], start_date=request.start_date.isoformat(), end_date=request.end_date.isoformat(),
                signals=signals, now_ms=now_ms, config=request.model_dump(mode="json", exclude=set(_SOURCE_KEYS)))


def _nice():
    try:
        os.nice(10)
    except OSError:
        pass


def _finish(db_path, replay_id, result=None, error=None):
    with transaction(db_path) as connection:
        connection.execute("UPDATE option_history_replays SET status=?, result_json=?, error=?, finished_at=? WHERE id=?",
                           ("failed" if error else "completed", json.dumps(result, separators=(",", ":"), allow_nan=False) if result else None, error,
                            stamp(datetime.now(UTC)), replay_id))


def _work(db_path, replay_id, spec, runner):
    try:
        try:
            _finish(db_path, replay_id, result=runner(db_path, spec))
        except OptionHistoryError as error:
            _finish(db_path, replay_id, error=str(error)[:300])
        except Exception as error:      # noqa: BLE001 - the job's row must say that it failed
            log.exception("Option replay failed")
            _finish(db_path, replay_id, error=f"The replay stopped on an unexpected error ({type(error).__name__}).")
    finally:
        with _lock:
            _active.discard(replay_id)


def _in_process(db_path, spec):
    """A separate low-priority process, so a long replay never competes with the trading loop for the interpreter."""
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"), initializer=_nice) as pool:
        return pool.submit(run_replay, db_path, spec).result()


def start_replay(db_path, request: ReplayRequest, *, synchronous=False, now: datetime | None = None) -> dict:
    profile_id, replay_id = str(request.profile_id), "or_" + uuid4().hex
    spec = build_spec(db_path, profile_id, request, now=now)
    shown = request.model_dump(mode="json", exclude={"profile_id", "name"})
    shown["signals"] = {k: v for k, v in shown["signals"].items() if k not in ("run_id", "items")}
    if isinstance(request.signals, SubmittedSignals):
        shown["signals"]["count"] = len(request.signals.items)
    with _lock:
        if len(_active) >= MAX_ACTIVE:
            raise OptionHistoryError("Two replays are already running. Wait for one to finish.", 409)
        _active.add(replay_id)
    try:
        with transaction(db_path) as connection:
            if connection.execute("SELECT COUNT(*) FROM option_history_replays WHERE profile_id=?", (profile_id,)).fetchone()[0] >= MAX_REPLAYS:
                raise OptionHistoryError(f"Keep at most {MAX_REPLAYS} replays. Delete one first.", 409)
            connection.execute("INSERT INTO option_history_replays (id, profile_id, name, status, request_json, created_at) VALUES (?, ?, ?, 'running', ?, ?)",
                               (replay_id, profile_id, request.name.strip() or "Replay", json.dumps(shown), stamp(datetime.now(UTC))))
    except BaseException:
        with _lock:
            _active.discard(replay_id)
        raise
    if synchronous:
        _work(db_path, replay_id, spec, run_replay)
    else:
        threading.Thread(target=_work, args=(db_path, replay_id, spec, _in_process), name="option-replay", daemon=True).start()
    return get_replay(db_path, replay_id, profile_id)


def _view(row, *, full):
    out = {k: row[k] for k in ("id", "name", "status", "error", "created_at", "finished_at")}
    if out["status"] == "running" and row["id"] not in _active:
        out.update(status="interrupted", error="The backend restarted before this replay finished. Run it again.")
    out["request"] = json.loads(row["request_json"])
    result = json.loads(row["result_json"]) if row["result_json"] else None
    if full:
        out["result"] = result
    else:
        out["summary"] = result and dict(evidence={k: result["evidence"][k] for k in ("source", "coverage_complete", "qualifies", "blocker_count")},
                                         signals=result["signals"], metrics=result["metrics"], comparison=result["comparison"], range=result["range"])
    return out


def get_replay(db_path, replay_id: str, profile_id: str) -> dict:
    with oh.reader(db_path) as connection:
        row = connection.execute("SELECT * FROM option_history_replays WHERE id=? AND profile_id=?", (replay_id, profile_id)).fetchone()
    if row is None:
        raise OptionHistoryError("Replay not found.", 404)
    return _view(row, full=True)


def list_replays(db_path, profile_id: str) -> list[dict]:
    with oh.reader(db_path) as connection:
        rows = connection.execute("SELECT * FROM option_history_replays WHERE profile_id=? ORDER BY created_at DESC LIMIT ?", (profile_id, MAX_REPLAYS)).fetchall()
    return [_view(row, full=False) for row in rows]


def delete_replay(db_path, replay_id: str, profile_id: str) -> None:
    with _lock:
        if replay_id in _active:
            raise OptionHistoryError("This replay is still running.", 409)
    with transaction(db_path) as connection:
        if not connection.execute("DELETE FROM option_history_replays WHERE id=? AND profile_id=?", (replay_id, profile_id)).rowcount:
            raise OptionHistoryError("Replay not found.", 404)
