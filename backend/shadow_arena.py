"""Shadow arena: one frozen Champion and up to four challengers traded in isolated virtual books on the same live feed.

Nothing here can place a paper or live order, change an automation, a prompt or a rule. Writes stay in arena tables.
``build_arena_report`` compares the books for a human; it never promotes anything.

One step (``step_experiment``):
* The market and news inputs are copied and checked once, before any run is evaluated. A bar, quote or news item stamped
  after ``as_of_utc`` is refused. Every run then gets its own copy of that one snapshot, and its digest is stored with
  every point. A bar that is still forming must hold only prices up to ``as_of_utc``; its stamp cannot prove that.
* In each book the stops come first, then buys that waited, then the evaluator's decision. Fills need a fresh quote in
  the regular session and pay the quoted spread, or the backend/costs.py spread when that is wider, plus slippage. Sells
  also pay the regulatory fees. Buys pass the swing spread and quote-age gate of backend/risk.py.
* Stops move only after a completed bar (backend/exits.py). They trigger on bars that began after the entry and on the
  current bid. Targets and scale-outs belong to the evaluator, except a target that the target advisor has moved.
* Only a challenger with an AI flag asks the hook. It can veto buys and propose targets, nothing else. Without a usable
  answer no reviewed buy happens (a failed model call never creates a position); exits never wait for it.
* All points of a step are written in one transaction. An evaluator error of the Champion stops the step and stores
  nothing. An error of a challenger's evaluator or hook is recorded on that challenger alone.

``execution_delay_steps=1`` fills buys at the next step's quote. ``news_rag`` uses it by default, because its answer comes
after the snapshot, and ``delayed_python`` is the control with the same wait and no model. Exits are never delayed.

Units: ``*_pct`` columns and evaluator values are fractions of equity. The report states percent and says so.
API spend is kept beside the book (never taken from its cash) and subtracted once, in the report.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_right
from contextlib import closing
import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
from time import perf_counter
from uuid import uuid4

from . import ai_router, costs, exits, risk
from .backtest import BacktestRequest, atr_series, daily_ratio_metrics
from .brokers.redaction import redact_personal
from .database import BUSY_TIMEOUT_MS
from .paper import stamp, transaction
from .timeframes import EASTERN, session_bounds
from .workspace import DEFAULT_PROFILE_ID

log = logging.getLogger(__name__)

MAX_CHALLENGERS = 4
RUNNING, STOPPED = "running", "stopped"
CHAMPION, CHALLENGER = "champion", "challenger"
DEFENSIVE = "defensive"
RISK_LEVELS = tuple(risk.RISK_PCT)
AI_FLAGS = ("ai_enabled", "news_rag_enabled", "target_advisor_enabled")
BASE_CONFIG = {"risk_level": "balanced", "overrides": {}, "ai_enabled": False, "news_rag_enabled": False,
               "target_advisor_enabled": False, "execution_delay_steps": 0, "daily_api_spend_cap": 2.0}
PRESETS = {
    "news_rag": {"news_rag_enabled": True, "target_advisor_enabled": False, "execution_delay_steps": 1},
    "target_advisor": {"news_rag_enabled": False, "target_advisor_enabled": True},
    "delayed_python": {"news_rag_enabled": False, "target_advisor_enabled": False, "execution_delay_steps": 1},
    "custom": {},
}
MAX_CONFIG_CHARS = 20_000
MIN_HOLD = timedelta(hours=24)
OVERRIDING_REASONS = ("hard_stop", "trailing_stop", "break_even_stop", "adverse_news")
ATR_PERIOD = 14
LIMITS = risk.stock_limits_for("swing")
LOOK_AHEAD_TOLERANCE = timedelta(milliseconds=LIMITS.max_future_skew_ms)      # clock skew between venue and backend
HOOK_TIMEOUT_SECONDS = 20.0
HOOK_KEYS = {"incomplete", "vetoes", "unreviewed", "targets", "api_spend"}
MIN_MATCHED_DAYS = 20                  # legacy pairwise check, preliminary only in prospective comparisons
MIN_REVIEW_COVERAGE = 0.9
LATENCY_SAMPLE = 2000                  # newest points used for the p95
RECENT_DIVERGENCES = 20
_SEC_FEE, _TAF, _TAF_MAX = (BacktestRequest.model_fields[name].default
                            for name in ("sec_fee_per_million", "taf_per_share", "taf_max"))
_NEWS_TIMES = {"published_utc", "published_at", "as_of_utc", "fetched_at", "created_at"}
_EPS = 1e-9
_hooks_running: dict[str, threading.Thread] = {}


class ArenaError(ValueError):
    """The arena cannot continue honestly: an unusable input, or an evaluator reply outside the contract."""


class NotFound(ArenaError):
    """No such experiment."""


# --------------------------------------------------------------------------- small helpers

def _moment(value) -> datetime:
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ArenaError("Times must include a timezone.")
    return at.astimezone(UTC)


def _finite(value, where, *, minimum=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or minimum is not None and value < minimum:
        raise ArenaError(f"{where} must be a finite number{'' if minimum is None else f' of at least {minimum}'}, "
                         f"not {value!r}.")
    return float(value)


def _whole(value, where) -> int:
    if _finite(value, where, minimum=0) != int(value):
        raise ArenaError(f"{where} must be a whole number of shares, not {value!r}.")
    return int(value)


def _text(value, limit=160) -> str:
    """Short single-line text without credentials or personal data. Hook reasons are untrusted model output."""
    return " ".join(redact_personal(str(value or "")).split())[:limit]


def _json(value) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _reader(db_path):
    connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    return closing(connection)


# --------------------------------------------------------------------------- configuration

def _public(value, where, limit):
    """Refuse text or JSON that carries credentials, account or profile identifiers, or an email address."""
    if ai_router.outbound(value) != value:
        raise ArenaError(f"{where} must not contain credentials, account or profile ids, or email addresses.")
    if len(value if isinstance(value, str) else _json(value)) > limit:
        raise ArenaError(f"{where} is too long.")
    return value


def _label(value, where, limit=60) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ArenaError(f"{where} is required.")
    return _public(value.strip(), where, limit)


def normalize_config(config, *, role=CHALLENGER, kind=None) -> dict:
    """The complete, validated configuration of one run. Unknown keys are refused instead of ignored."""
    if config is not None and not isinstance(config, dict):
        raise ArenaError("A run configuration must be an object.")
    try:
        given = json.loads(_json(config or {}))
    except (TypeError, ValueError):
        raise ArenaError("A run configuration must be plain JSON.") from None
    kind = given.pop("kind", None) or kind or (CHAMPION if role == CHAMPION else "custom")
    if role == CHAMPION and kind != CHAMPION or role == CHALLENGER and kind not in PRESETS:
        raise ArenaError(f"Unknown {role} kind {str(kind)[:40]!r}.")
    if unknown := given.keys() - BASE_CONFIG.keys():
        raise ArenaError(f"Unknown configuration keys: {', '.join(sorted(unknown))[:200]}.")
    preset = PRESETS.get(kind, {})
    merged = {**BASE_CONFIG, **preset, **given}
    if merged["risk_level"] not in RISK_LEVELS:
        raise ArenaError(f"risk_level must be one of {', '.join(RISK_LEVELS)}.")
    if not isinstance(merged["overrides"], dict):
        raise ArenaError("overrides must be an object.")
    if {"variant", "history_only", "peak_equity", "entry_state", "entry_symbols"} & merged["overrides"].keys():
        raise ArenaError("Research variants are available only through the frozen comparison.")
    if any(not isinstance(merged[flag], bool) for flag in AI_FLAGS):
        raise ArenaError(f"{', '.join(AI_FLAGS)} must be true or false.")
    if role == CHAMPION and any(merged[flag] for flag in AI_FLAGS):
        raise ArenaError("The frozen Champion is Python only: its AI flags must stay off.")
    if any(merged[flag] != preset[flag] for flag in AI_FLAGS if flag in preset):
        raise ArenaError(f"The {kind} preset fixes its AI flags; use kind 'custom' for another combination.")
    reviewed = merged["news_rag_enabled"] or merged["target_advisor_enabled"]
    if "ai_enabled" in given and given["ai_enabled"] != reviewed:
        raise ArenaError("ai_enabled follows news_rag_enabled and target_advisor_enabled.")
    merged["ai_enabled"] = reviewed
    delay = merged["execution_delay_steps"]
    if type(delay) is not int or delay not in (0, 1):
        raise ArenaError("execution_delay_steps must be 0 or 1.")
    if role == CHAMPION and delay or kind == "delayed_python" and not delay:
        raise ArenaError("Only the delayed_python control must, and the Champion must not, delay its buys.")
    _finite(merged["daily_api_spend_cap"], "daily_api_spend_cap", minimum=0)
    return _public({"kind": kind, **merged}, "The configuration", MAX_CONFIG_CHARS)


# --------------------------------------------------------------------------- experiments

def create_experiment(db_path, *, name, champion_config, challengers, initial_cash=100_000.0, note=None, now=None,
                      profile_id=DEFAULT_PROFILE_ID) -> dict:
    """Start one experiment: the Champion and every challenger get their own book with ``initial_cash``.

    A challenger is ``{"kind": ..., "label": ..., "config": {...}}``; ``kind`` is a key of PRESETS and defaults to
    "custom", ``label`` defaults to the kind."""
    challengers = list(challengers or ())
    if len(challengers) > MAX_CHALLENGERS:
        raise ArenaError(f"An experiment holds at most {MAX_CHALLENGERS} challengers.")
    cash = _finite(initial_cash, "initial_cash", minimum=1)
    champion = normalize_config(champion_config, role=CHAMPION)
    runs = [(CHAMPION, "Champion", champion)]
    for item in challengers:
        if not isinstance(item, dict) or item.keys() - {"kind", "label", "config"}:
            raise ArenaError("A challenger is an object with kind, label and config.")
        config = normalize_config(item.get("config"), kind=item.get("kind"))
        if item.get("kind") not in (None, config["kind"]):
            raise ArenaError("A challenger names two different kinds.")
        runs.append((CHALLENGER, _label(item.get("label") or config["kind"], "A challenger label"), config))
    if len({label.casefold() for _, label, _ in runs}) != len(runs):
        raise ArenaError("Every run needs its own label.")
    name = _label(name, "A name", 120)
    note = _label(note, "The note", 1000) if note else None
    started = stamp(_moment(now or datetime.now(UTC)))
    with transaction(db_path) as connection:
        experiment = _create(connection, str(profile_id), name, runs, cash, started, note)
    return get_experiment(db_path, experiment)


def _create(connection, profile_id, name, runs, cash, started, note=None):
    experiment = uuid4().hex
    connection.execute("""INSERT INTO arena_experiments (id, name, status, champion_config_json, started_at, created_at,
                          note, profile_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                       (experiment, name, RUNNING, _json(runs[0][2]), started, started, note, profile_id))
    for role, label, config in runs:
        run = uuid4().hex
        connection.execute("""INSERT INTO arena_runs (id, experiment_id, role, label, config_json, initial_cash, status,
                              created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                           (run, experiment, role, label, _json(config), cash, RUNNING, started))
        _insert_point(connection, _Book(run, role, label, config, cash), started, {})
    return experiment


def stop_experiment(db_path, experiment_id, *, now=None) -> dict:
    """End an experiment. Its points stay; stopping it again changes nothing."""
    ended = stamp(_moment(now or datetime.now(UTC)))
    with transaction(db_path) as connection:
        row = connection.execute("SELECT status, started_at FROM arena_experiments WHERE id=?", (str(experiment_id),)).fetchone()
        if row is None:
            raise NotFound("Arena experiment not found.")
        if row["status"] != STOPPED:
            if ended < row["started_at"]:
                raise ArenaError("An experiment cannot end before it started.")
            connection.execute("UPDATE arena_experiments SET status=?, ended_at=? WHERE id=?",
                               (STOPPED, ended, str(experiment_id)))
            connection.execute("UPDATE arena_runs SET status=? WHERE experiment_id=?", (STOPPED, str(experiment_id)))
    return get_experiment(db_path, experiment_id)


def _experiment(row) -> dict:
    return {**{key: row[key] for key in ("id", "name", "status", "started_at", "ended_at", "created_at", "note")},
            "champion_config": json.loads(row["champion_config_json"])}


def _runs(connection, experiment_id) -> list[dict]:
    rows = connection.execute("""SELECT id, role, label, config_json, initial_cash, status, created_at FROM arena_runs
                                 WHERE experiment_id=? ORDER BY role DESC, rowid""", (experiment_id,)).fetchall()
    return [{**{key: row[key] for key in ("id", "role", "label", "initial_cash", "status", "created_at")},
             "config": json.loads(row["config_json"])} for row in rows]


def _latest(connection, run_id):
    return connection.execute("SELECT * FROM arena_equity_points WHERE arena_run_id=? ORDER BY as_of_utc DESC LIMIT 1",
                              (run_id,)).fetchone()


def list_experiments(db_path, *, status=None, limit=50, profile_id=None) -> list[dict]:
    """The newest experiments first, each with its runs."""
    limit = max(1, min(int(limit), 200))
    filters = {key: value for key, value in (("status", status), ("profile_id", profile_id)) if value is not None}
    where = "WHERE " + " AND ".join(f"{key}=?" for key in filters) if filters else ""
    values = (*filters.values(), limit)
    with _reader(db_path) as connection:
        rows = connection.execute(f"SELECT * FROM arena_experiments {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                  values).fetchall()
        return [{**_experiment(row), "runs": _runs(connection, row["id"])} for row in rows]


def get_experiment(db_path, experiment_id) -> dict | None:
    """One experiment with every run's newest point: its value, holdings and the decisions of that step."""
    with _reader(db_path) as connection:
        row = connection.execute("SELECT * FROM arena_experiments WHERE id=?", (str(experiment_id),)).fetchone()
        if row is None:
            return None
        runs = _runs(connection, row["id"])
        for run in runs:
            run["latest"] = _view(_latest(connection, run["id"]))
    return {**_experiment(row), "runs": runs}


def _view(point) -> dict:
    metrics = json.loads(point["metrics_json"])
    state = metrics.pop("state")
    held = [{key: position[key] for key in ("symbol", "sleeve", "quantity", "entry_price", "mark", "target", "opened_at",
                                            "min_hold_until", "scaled_out")}
            | {"stop_price": position["state"] and position["state"]["stop"]} for position in state["positions"].values()]
    return {**{key: point[key] for key in ("as_of_utc", "equity", "cash", "positions_value", "drawdown_pct",
                                           "open_stop_risk_pct", "turnover", "api_spend")}, **metrics, "positions": held}


# --------------------------------------------------------------------------- the frozen snapshot

def _bar_start(bar) -> datetime:
    if bar.get("timestamp") is not None:
        return _moment(bar["timestamp"])
    if bar.get("ts_ms") is not None:
        return datetime.fromtimestamp(bar["ts_ms"] / 1000, UTC)
    raise ArenaError("Every bar needs a timestamp.")


def _refuse_future_news(value, limit, where):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _NEWS_TIMES and item is not None and _moment(item) > limit:
                raise ArenaError(f"{where} holds {key} {item}, which is after the step's as_of_utc.")
            _refuse_future_news(item, limit, where)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_future_news(item, limit, where)


class _Snapshot:
    """The one set of inputs of a step. ``inputs()`` hands out fresh copies, so no run can change another run's view."""

    def __init__(self, as_of, bars_by_symbol, quotes_by_symbol, event_statuses, adverse_news):
        self.as_of = as_of
        self.bars = {symbol: [dict(bar) for bar in series] for symbol, series in (bars_by_symbol or {}).items()}
        self.quotes = {symbol: dict(quote) for symbol, quote in (quotes_by_symbol or {}).items() if quote}
        self.events, self.news = copy.deepcopy(event_statuses or {}), copy.deepcopy(adverse_news or {})
        limit = as_of + LOOK_AHEAD_TOLERANCE
        self.starts = {}
        for symbol, series in self.bars.items():
            starts = self.starts[symbol] = [_bar_start(bar) for bar in series]
            if any(later <= earlier for earlier, later in zip(starts, starts[1:])):
                raise ArenaError(f"The bars of {symbol} are not in time order.")
            if starts and starts[-1] > as_of:
                raise ArenaError(f"A bar of {symbol} starts after the step's as_of_utc.")
        for symbol, quote in self.quotes.items():
            for at in (risk.quote_time_ms(quote), risk._num(quote.get("recv_ts_ms"))):
                if at and at > risk.to_ms(limit):
                    raise ArenaError(f"The quote of {symbol} is stamped after the step's as_of_utc.")
        for value, where in ((self.events, "event_statuses"), (self.news, "adverse_news")):
            _refuse_future_news(value, limit, where)
        content = json.dumps([stamp(as_of), self.bars, self.quotes, self.events, self.news], sort_keys=True, default=str)
        self.id = sha256(content.encode()).hexdigest()[:16]
        bounds = session_bounds(as_of.astimezone(EASTERN).date())
        self.in_session = bool(bounds) and bounds[0] <= as_of <= bounds[1]
        self._atr = {}

    def inputs(self) -> dict:
        return {"as_of": self.as_of, "bars_by_symbol": {symbol: [dict(bar) for bar in series[:self.completed(symbol)]]
                                                        for symbol, series in self.bars.items()},
                "event_statuses": copy.deepcopy(self.events), "adverse_news": copy.deepcopy(self.news)}

    def completed(self, symbol) -> int:
        """How many of the symbol's bars are over at ``as_of``. The last one's length comes from the bars before it; a
        daily bar ends with its session. A lone, unlabelled observation is a minute candle."""
        starts = self.starts.get(symbol, [])
        if not starts:
            return 0
        recent = starts[-12:]
        width = min((b - a for a, b in zip(recent, recent[1:])), default=timedelta(minutes=1))
        if self.bars[symbol][-1].get("interval") == "1d":
            width = timedelta(days=1)
        end = starts[-1] + width
        if width >= timedelta(hours=20):
            bounds = session_bounds(starts[-1].astimezone(EASTERN).date())
            end = bounds[1] if bounds else starts[-1] + timedelta(days=1)
        return len(starts) - (end > self.as_of)

    def atr(self, symbol) -> list:
        if symbol not in self._atr:
            self._atr[symbol] = atr_series(self.bars.get(symbol, []), ATR_PERIOD, live_rules=True)
        return self._atr[symbol]

    def last_atr(self, symbol):
        count = self.completed(symbol)
        return self.atr(symbol)[count - 1] if count else None

    def price(self, symbol):
        """The symbol's value now: the middle of a two-sided quote, else the last trade, else the newest bar's close."""
        quote = self.quotes.get(symbol, {})
        bid, ask, last = (risk._num(quote.get(name)) for name in ("bid", "ask", "last"))
        if bid and ask and 0 < bid <= ask:
            return (bid + ask) / 2
        if last and last > 0:
            return last
        count = self.completed(symbol)
        return risk._num(self.bars[symbol][count - 1].get("close")) if count else None

    def sell_price(self, symbol):
        """What a market sale gets now, or None without a fresh bid in the regular session."""
        quote = self.quotes.get(symbol, {})
        bid, ask = risk._num(quote.get("bid")), risk._num(quote.get("ask"))
        if not self.in_session or not bid or bid <= 0 or ask is not None and ask < bid \
                or risk.check_quote_age(quote, self.as_of, LIMITS)[0]:
            return None
        middle = (bid + ask) / 2 if ask else bid
        return max(0.0, min(bid - bid * costs.SLIPPAGE_BPS / 10_000, middle - costs.fill_friction(symbol, middle, self.as_of)))

    def buy_price(self, symbol):
        """(price, None) of a market buy now, or (None, reason)."""
        if not self.in_session:
            return None, "market_closed"
        if symbol not in self.quotes:
            return None, "no_quote"
        gate = risk.entry_gates(self.quotes[symbol], now=self.as_of, limits=LIMITS)
        if not gate.ok:
            return None, gate.codes[0]
        ask, middle = gate.metrics["ask"], gate.metrics["mid"]
        return max(ask + ask * costs.SLIPPAGE_BPS / 10_000, middle + costs.fill_friction(symbol, middle, self.as_of)), None


# --------------------------------------------------------------------------- the evaluator's reply

@dataclass(frozen=True)
class _Reply:
    regime: str
    exits: list
    entries: list
    fund: str | None                       # the defensive fund, held at exactly ``fund_quantity`` shares
    fund_quantity: int
    skipped: list


def _items(reply, key) -> list[dict]:
    items = reply.get(key)
    if not isinstance(items, list) or any(not isinstance(item, dict) or not isinstance(item.get("symbol"), str)
                                          for item in items):
        raise ArenaError(f"The evaluator's {key} must be a list of objects with a symbol.")
    return items


def _parse_reply(reply, held) -> _Reply:
    """Check everything a book will act on before it acts, so a bad reply can never leave a half-changed book."""
    if not isinstance(reply, dict) or not isinstance(reply.get("macro_regime"), dict):
        raise ArenaError("The evaluator must return an object with macro_regime.")
    for key in ("open_stop_risk_pct", "stop_risk_cap_pct"):
        _finite(reply.get(key), f"The evaluator's {key}", minimum=0)
    sells, buys = [], []
    for item in _items(reply, "exits"):
        symbol, quantity = item["symbol"], item.get("quantity")
        if symbol not in held:
            raise ArenaError(f"The evaluator sells {symbol}, which this book does not hold.")
        reason = _text(item.get("reason") or "unknown", 60)
        sells.append({"symbol": symbol, "reason": reason,
                      "quantity": None if quantity is None else _whole(quantity, "exits[].quantity"),
                      "override": bool(item.get("override_min_hold")) or reason in OVERRIDING_REASONS})
    for item in _items(reply, "entries"):
        symbol, sleeve = item["symbol"], item.get("sleeve")
        if not isinstance(sleeve, str) or not sleeve:
            raise ArenaError(f"The entry of {symbol} names no sleeve.")
        entry = {"symbol": symbol, "sleeve": sleeve, "quantity": _whole(item.get("quantity"), "entries[].quantity")}
        if sleeve != DEFENSIVE:
            entry["stop_distance"] = _finite(item.get("stop_distance"), "entries[].stop_distance", minimum=_EPS)
            try:
                entry["exit_profile"] = exits.ExitProfile.from_dict(item.get("exit_profile")).to_dict()
            except ValueError as error:
                raise ArenaError(f"The exit profile of {symbol} is invalid: {error}") from None
        entry["min_hold_until"] = item.get("min_hold_until") and stamp(_moment(item["min_hold_until"]))
        if entry["quantity"]:
            buys.append(entry)
    allocation, fund, quantity = reply.get("defensive_allocation"), None, 0
    if allocation is not None:
        if not isinstance(allocation, dict) or not isinstance(allocation.get("symbol"), str):
            raise ArenaError("defensive_allocation must be None or an object with a symbol.")
        fund, quantity = allocation["symbol"], _whole(allocation.get("quantity"), "defensive_allocation.quantity")
        buys = [entry for entry in buys if entry["sleeve"] != DEFENSIVE or entry["symbol"] != fund]
    return _Reply(_text(reply["macro_regime"].get("label"), 40), sells, buys, fund, quantity,
                  [(item["symbol"], _text(item.get("reason") or "unknown", 60)) for item in _items(reply, "skipped")])


def _default_evaluator():
    try:
        from . import multi_sleeve
    except ImportError as error:
        raise ArenaError(f"The multi-sleeve allocator is not available in this checkout ({error}).") from None

    def evaluate(*, config, **inputs):
        resolved = multi_sleeve.resolve_config(config["risk_level"], config["overrides"] or None)
        return multi_sleeve.evaluate_portfolio(config=resolved, **inputs)
    return evaluate


# --------------------------------------------------------------------------- one virtual book

def last_purchase(position) -> datetime:
    """An addition can tighten the stop. A bar that began before it must not trigger the new one."""
    return _moment(position.get("added_at") or position["opened_at"])


def _tallies() -> dict:
    return {name: {"count": 0, "dollars": 0.0}
            for name in ("skipped_winners", "avoided_losses", "added_winners", "added_losers", "flat")}


@dataclass
class _Book:
    """Everything one run owns. ``state()`` is stored with every point and is all that a restart needs."""
    run_id: str
    role: str
    label: str
    config: dict
    initial_cash: float
    cash: float | None = None
    positions: dict = field(default_factory=dict)          # symbol -> position
    waiting_exits: dict = field(default_factory=dict)      # symbol -> an exit that still needs a usable quote
    waiting_entries: list = field(default_factory=list)    # buys for the next step (execution_delay_steps)
    sequence: int = 0
    peak: float | None = None
    turnover: float = 0.0                                  # dollars bought and sold
    trading_costs: float = 0.0
    closed_trades: int = 0
    api_spend: float = 0.0
    spend_day: list = field(default_factory=lambda: [None, 0.0])
    decisions: int = 0
    latency_ms: float = 0.0
    reviews: dict = field(default_factory=lambda: {"needed": 0, "failed": 0, "timed_out": 0})
    evaluator_failures: int = 0
    deferred: list = field(default_factory=list)           # Champion positions this book may still enter next step
    divergences: list = field(default_factory=list)        # open counterfactuals
    tallies: dict = field(default_factory=_tallies)        # closed counterfactuals
    recent: list = field(default_factory=list)
    entry_state: dict = field(default_factory=dict)
    closing_peak: float | None = None
    receivables: dict = field(default_factory=dict)

    def __post_init__(self):
        self.cash = float(self.initial_cash) if self.cash is None else self.cash
        self.peak = float(self.initial_cash) if self.peak is None else self.peak
        self.closing_peak = float(self.initial_cash) if self.closing_peak is None else self.closing_peak
        self.fills, self.skips, self.opened, self.closed, self.unpriced = [], [], [], {}, []       # this step only

    STATE = ("cash", "positions", "waiting_exits", "waiting_entries", "sequence", "peak", "turnover", "trading_costs",
             "closed_trades", "api_spend", "spend_day", "decisions", "latency_ms", "reviews", "evaluator_failures",
             "deferred", "divergences", "tallies", "recent", "entry_state", "closing_peak", "receivables")

    def state(self) -> dict:
        return {name: getattr(self, name) for name in self.STATE}

    # ---- fills

    def skip(self, symbol, reason, side="buy"):
        self.skips.append({"symbol": symbol, "side": side, "reason": reason})

    def _fill(self, side, position, quantity, price, reference, reason, fees=0.0, **more):
        self.turnover += quantity * price
        self.trading_costs += quantity * abs(reference - price) + fees
        self.fills.append({"side": side, "symbol": position["symbol"], "sleeve": position["sleeve"], "quantity": quantity,
                           "price": round(price, 6), "fees": round(fees, 6), "reason": reason,
                           "position_id": position["id"], **more})

    def _sell(self, position, quantity, price, reference, reason, at):
        fees = quantity * price * _SEC_FEE / 1_000_000 + min(_TAF * quantity, _TAF_MAX)
        self.cash += quantity * price - fees
        position["proceeds"] += quantity * price - fees
        position["quantity"] -= quantity
        position["mark"] = price
        if position["quantity"]:
            if position["state"]:
                position["state"]["remaining_quantity"] = float(position["quantity"])
            self._fill("sell", position, quantity, price, reference, reason, fees)
            return
        net = position["proceeds"] - position["paid"]
        self._fill("sell", position, quantity, price, reference, reason, fees, closed=True, net_pnl=round(net, 6),
                   opened_at=position["opened_at"], closed_at=stamp(at))
        self.closed_trades += 1
        self.closed[position["id"]] = position
        del self.positions[position["symbol"]]
        self.waiting_exits.pop(position["symbol"], None)

    def _buy(self, entry, snapshot):
        symbol, sleeve, wanted = entry["symbol"], entry["sleeve"], entry["quantity"]
        held = self.positions.get(symbol)
        if held and (sleeve != held["sleeve"] or sleeve not in (DEFENSIVE, "spy_core")):
            return self.skip(symbol, "already_held")
        price, refused = snapshot.buy_price(symbol)
        if refused:
            return self.skip(symbol, refused)
        distance = entry.get("stop_distance")
        if distance is not None and distance >= price:
            return self.skip(symbol, "stop_below_zero")
        quantity = min(wanted, max(0, math.floor(self.cash / price + _EPS)))
        if not quantity:
            return self.skip(symbol, "insufficient_cash")
        if not held:
            self.sequence += 1
            held = self.positions[symbol] = self._open(entry, price, quantity, snapshot)
            self.opened.append(held["id"])
        else:
            held["entry_price"] = (held["entry_price"] * held["quantity"] + price * quantity) / (held["quantity"] + quantity)
            held["quantity"] += quantity
            if sleeve == "spy_core":
                held["added_at"] = stamp(snapshot.as_of)
                state = held["state"]
                state.update(entry_price=held["entry_price"], quantity=state["quantity"] + quantity,
                             remaining_quantity=float(held["quantity"]), high_water=max(price, state["high_water"]),
                             stop=max(state["stop"], price - distance))
                held["initial_risk"] = state["initial_risk_per_unit"] = max(
                    .01, held["entry_price"] - state["stop"])
        self.cash -= quantity * price
        held["paid"] += quantity * price
        self._fill("buy", held, quantity, price, snapshot.price(symbol), "entry",
                   **({"wanted": wanted} if quantity < wanted else {}))

    def _open(self, entry, price, quantity, snapshot) -> dict:
        symbol, sleeve, distance = entry["symbol"], entry["sleeve"], entry.get("stop_distance")
        atr = snapshot.last_atr(symbol)
        position = {"id": f"{symbol}-{self.sequence}", "symbol": symbol, "sleeve": sleeve, "quantity": quantity,
                    "entry_price": price, "opened_at": stamp(snapshot.as_of), "min_hold_until": None, "scaled_out": False,
                    "initial_risk": distance, "atr": atr, "paid": 0.0, "proceeds": 0.0, "mark": price, "bars_through": None,
                    "profile": None, "state": None, "target": None, "target_adjustments": []}
        if sleeve != DEFENSIVE:
            floor = stamp(snapshot.as_of + MIN_HOLD)
            position["min_hold_until"] = max(floor, entry.get("min_hold_until") or floor)
            profile = exits.ExitProfile.from_dict(entry["exit_profile"])
            position["target"] = price + profile.target_atr * atr if profile.target_atr and atr else None
            # Only the stops act here. The evaluator decides scale-outs, targets and signal exits.
            position["profile"] = replace(profile, scale_out=(), target_atr=None, signal_reversal=False, regime_exit=False,
                                          max_hold_bars=None, flatten="none", event_exit="none").to_dict()
            position["state"] = exits.ExitState("long", price, float(quantity), float(quantity), distance,
                                                price - distance, price).to_dict()
        return position

    # ---- a step, in this order

    def protect(self, snapshot):
        """Stops and moved targets, before anything else happens in the step."""
        for position in list(self.positions.values()):
            if position["state"] and not self._bar_stops(position, snapshot):
                self._quote_exits(position, snapshot)

    def _bar_stops(self, position, snapshot) -> bool:
        """Step the bars that began after the last purchase. A forming bar can only trigger the stop, never move it."""
        symbol = position["symbol"]
        starts, completed, atr = snapshot.starts.get(symbol, []), snapshot.completed(symbol), snapshot.atr(symbol)
        first = bisect_right(starts, last_purchase(position) - timedelta(microseconds=1))
        if position["bars_through"]:
            first = max(first, bisect_right(starts, _moment(position["bars_through"])))
        for index in range(first, len(starts)):
            bar, done = snapshot.bars[symbol][index], index < completed
            context = {"atr": atr[index], "cost_allowance_per_unit":
                       2 * costs.fill_friction(symbol, position["entry_price"], snapshot.as_of)} if done else {}
            actions, state = exits.step(position["profile"], position["state"], bar, context)
            if actions[-1].kind == "exit":
                reference = actions[-1].price
                price = max(0.0, reference - costs.fill_friction(symbol, reference, snapshot.as_of))
                self._sell(position, position["quantity"], price, reference, _stop_name(actions[-1].reason), snapshot.as_of)
                return True
            if done:
                position["state"], position["bars_through"] = state.to_dict(), stamp(starts[index])
        return False

    def _quote_exits(self, position, snapshot):
        symbol, state, price = position["symbol"], position["state"], snapshot.sell_price(position["symbol"])
        if price is None:
            return
        bid = risk._num(snapshot.quotes[symbol]["bid"])
        state["high_water"] = max(state["high_water"], bid)
        if bid <= state["stop"]:
            self._sell(position, position["quantity"], price, snapshot.price(symbol) or price,
                       _stop_name(state["stop_reason"]), snapshot.as_of)
        elif position["target_adjustments"] and bid >= position["target"]:
            self._sell(position, position["quantity"], price, snapshot.price(symbol) or price, "take_profit",
                       snapshot.as_of)

    def execute(self, snapshot):
        """Sales that wait for a quote first, then the buys, the defensive fund last so it never takes their cash."""
        for symbol, order in list(self.waiting_exits.items()):
            position, price = self.positions[symbol], snapshot.sell_price(symbol)
            if price is None:
                self.skip(symbol, "no_usable_quote", "sell")
                continue
            del self.waiting_exits[symbol]
            quantity = position["quantity"] if order["quantity"] is None else min(order["quantity"], position["quantity"])
            if quantity:
                position["scaled_out"] |= order["reason"] == "scale_out"
                self._sell(position, quantity, price, snapshot.price(symbol) or price, order["reason"], snapshot.as_of)
        entries, self.waiting_entries = self.waiting_entries, []
        for entry in sorted(entries, key=lambda entry: entry["sleeve"] == DEFENSIVE):
            self._buy(entry, snapshot)

    def mark(self, snapshot):
        self.unpriced = []
        for symbol, position in self.positions.items():
            price = snapshot.price(symbol)
            if price is None:
                self.unpriced.append(symbol)               # keeps its last value, and the point says so
            else:
                position["mark"] = price
            position["atr"] = snapshot.last_atr(symbol) or position["atr"]

    @property
    def positions_value(self) -> float:
        return math.fsum(position["quantity"] * position["mark"] for position in self.positions.values())

    @property
    def equity(self) -> float:
        return self.cash + self.positions_value + math.fsum(self.receivables.values())

    @property
    def stop_risk(self) -> float:
        """Loss from the entry prices to the stops, as a fraction of equity."""
        basis = "mark" if "variant" in self.config else "entry_price"
        at_risk = math.fsum(max(0.0, position[basis] - position["state"]["stop"]) * position["quantity"]
                            for position in self.positions.values() if position["state"])
        return at_risk / self.equity if self.equity > 0 else 0.0

    def describe(self) -> dict:
        """The evaluator's ``open_positions``."""
        return {symbol: {
            "quantity": held["quantity"], "entry_price": held["entry_price"],
            "stop_price": held["state"] and held["state"]["stop"],
            "high_water": held["state"]["high_water"] if held["state"] else max(held["entry_price"], held["mark"]),
            "sleeve": held["sleeve"], "opened_at": held["opened_at"], "min_hold_until": held["min_hold_until"],
            "scaled_out": held["scaled_out"], "break_even_active": bool(held["state"] and held["state"]["breakeven_done"]),
            "atr": held["atr"], "initial_risk": held["initial_risk"]} for symbol, held in self.positions.items()}

    def decide(self, reply: _Reply, snapshot, *, queue_only=False):
        """Turn a checked reply into orders of this book."""
        for symbol, reason in reply.skipped:
            self.skip(symbol, reason)
        for order in reply.exits:
            held = self.positions[order["symbol"]]
            if not order["override"] and held["min_hold_until"] and snapshot.as_of < _moment(held["min_hold_until"]):
                self.skip(order["symbol"], "minimum_hold", "sell")
            elif order["reason"] == "take_profit" and held["target_adjustments"] and held["mark"] < held["target"]:
                self.skip(order["symbol"], "adjusted_target_not_reached", "sell")
            else:
                waiting = self.waiting_exits.get(order["symbol"])
                if waiting is None or waiting["quantity"] is not None and order["quantity"] is None:
                    self.waiting_exits[order["symbol"]] = {"quantity": order["quantity"], "reason": order["reason"]}
        self.waiting_entries = list(reply.entries)
        if reply.fund:
            held = self.positions.get(reply.fund)
            missing = reply.fund_quantity - (held["quantity"] if held else 0)
            if held and held["sleeve"] != DEFENSIVE:
                self.skip(reply.fund, "already_held")
            elif missing > 0:
                self.waiting_entries.append({"symbol": reply.fund, "sleeve": DEFENSIVE, "quantity": missing})
            elif missing < 0:
                self.waiting_exits.setdefault(reply.fund, {"quantity": -missing, "reason": "defensive_rebalance"})
        if queue_only:
            return
        if self.config["execution_delay_steps"] == 0:
            self.execute(snapshot)
        else:
            entries, self.waiting_entries = self.waiting_entries, []
            self.execute(snapshot)                         # sales never wait
            self.waiting_entries = entries

    # ---- divergence from the Champion

    def outcome(self, position_id):
        """(profit in dollars at the current mark, closed) of a position that was open when this step began."""
        position = self._own(position_id)
        return position["proceeds"] + position["quantity"] * position["mark"] - position["paid"], position_id in self.closed

    def _own(self, position_id) -> dict:
        known = {position["id"]: position for position in self.positions.values()}
        return self.closed[position_id] if position_id in self.closed else known[position_id]

    def compare(self, champion: _Book, at):
        """Follow every entry that only one of the two books made. The outcome is the one of the book that made it."""
        reasons = {skip["symbol"]: skip["reason"] for skip in self.skips if skip["side"] == "buy"}
        waiting, candidates = {entry["symbol"] for entry in self.waiting_entries}, self.deferred + champion.opened
        self.deferred = []
        for position_id in self.opened:                    # entered later than the Champion: the skip ends here
            symbol = self._own(position_id)["symbol"]
            self._resolve(champion, at, "skipped", symbol, "entered_later")
            mine = self._own(position_id)
            if mine["sleeve"] != DEFENSIVE and symbol not in {champion._own(item)["symbol"] for item in candidates} \
                    and symbol not in champion.positions:
                self._diverge("added", mine, "own_entry", at)
        held = set(self.positions) | {self._own(position_id)["symbol"] for position_id in self.opened}
        for position_id in candidates:
            theirs = champion._own(position_id)
            symbol = theirs["symbol"]
            if theirs["sleeve"] == DEFENSIVE:
                continue
            if symbol in held:
                if position_id in champion.opened:
                    self._resolve(champion, at, "added", symbol, "champion_entered_later")
            elif symbol in waiting and position_id not in champion.closed:
                self.deferred.append(position_id)
            else:
                self._diverge("skipped", theirs, reasons.get(symbol, "not_selected"), at)
        still_open = []
        for item in self.divergences:
            item["pnl"], closed = (champion if item["kind"] == "skipped" else self).outcome(item["position_id"])
            if closed:
                self._tally(item, at, "closed")
            else:
                still_open.append(item)
        self.divergences = still_open

    def _diverge(self, kind, position, reason, at):
        self.divergences.append({"kind": kind, "symbol": position["symbol"], "sleeve": position["sleeve"],
                                 "position_id": position["id"], "reason": reason, "since": stamp(at), "pnl": 0.0})

    def _resolve(self, champion, at, kind, symbol, why):
        """End an open divergence at the current mark because both books now hold the symbol."""
        for item in [item for item in self.divergences if item["kind"] == kind and item["symbol"] == symbol]:
            self.divergences.remove(item)
            item["pnl"] = (champion if kind == "skipped" else self).outcome(item["position_id"])[0]
            self._tally(item, at, why)

    def _tally(self, item, at, why):
        _count(self.tallies, item)
        self.recent = [*self.recent, {**item, "pnl": round(item["pnl"], 6), "resolved": why,
                                      "until": stamp(at)}][-RECENT_DIVERGENCES:]


def _stop_name(reason) -> str:
    return "hard_stop" if reason == "stop_loss" else reason


def _count(tallies, item):
    """A skipped entry that made money is a skipped winner, one that lost money an avoided loss."""
    pnl = item["pnl"]
    names = ("skipped_winners", "avoided_losses") if item["kind"] == "skipped" else ("added_winners", "added_losers")
    name = "flat" if abs(pnl) < 0.005 else names[pnl < 0]
    tallies[name]["count"] += 1
    tallies[name]["dollars"] += abs(pnl)


def _insert_point(connection, book: _Book, at: str, metrics: dict):
    equity = book.equity
    book.peak = book.closing_peak if "variant" in book.config else max(book.peak, equity)
    connection.execute(
        """INSERT INTO arena_equity_points (arena_run_id, as_of_utc, equity, cash, positions_value, drawdown_pct,
                                            open_stop_risk_pct, turnover, api_spend, metrics_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (book.run_id, at, equity, book.cash, book.positions_value, max(0., 1 - equity / book.peak), book.stop_risk,
         book.turnover, book.api_spend, _json({**metrics, "state": book.state()})))


# --------------------------------------------------------------------------- the challenger hook (Tier 2, out of band)

class _HookCall:
    """One hook call on its own daemon thread. A late answer is dropped, and the run is not asked again before its old
    call has ended."""

    def __init__(self, book, hook, request):
        self.book, self.reply, self.error, self.milliseconds = book, None, None, 0.0
        self.busy = (running := _hooks_running.get(book.run_id)) is not None and running.is_alive()
        if self.busy:
            return
        self.started = perf_counter()

        def call():
            try:
                self.reply = hook(request)
            except Exception as error:          # any fault of a hook is this challenger's result, never the arena's
                log.warning("Arena hook failed for run %s (%s).", book.run_id, type(error).__name__)
                self.error = type(error).__name__
            self.milliseconds = (perf_counter() - self.started) * 1000
        self.thread = _hooks_running[book.run_id] = threading.Thread(target=call, name="arena-hook", daemon=True)
        self.thread.start()

    def result(self, deadline) -> dict:
        """{status, error, api_spend, vetoes, unreviewed, targets}; every status but "ok" leaves the answer empty."""
        empty = {"status": "failed", "error": None, "api_spend": 0.0, "vetoes": {}, "unreviewed": [], "targets": {}}
        if self.busy:
            return {**empty, "status": "busy"}
        self.thread.join(max(0.0, deadline - perf_counter()))
        if self.thread.is_alive():
            self.milliseconds = (perf_counter() - self.started) * 1000
            return {**empty, "status": "timeout"}
        _hooks_running.pop(self.book.run_id, None)
        if self.error:
            return {**empty, "error": self.error}
        spend = 0.0
        try:
            if not isinstance(self.reply, dict) or self.reply.keys() - HOOK_KEYS:
                raise ArenaError("unexpected keys")
            spend = _finite(self.reply.get("api_spend", 0.0), "api_spend", minimum=0)
            vetoes, targets = self.reply.get("vetoes") or {}, self.reply.get("targets") or {}
            if not isinstance(vetoes, dict) or not isinstance(targets, dict) \
                    or any(not isinstance(item, dict) for item in targets.values()):
                raise ArenaError("vetoes and targets must be objects by symbol")
            return {**empty, "status": "ok", "api_spend": spend, "targets": targets,
                    "incomplete": bool(self.reply.get("incomplete") or self.reply.get("unreviewed")),
                    "vetoes": {str(symbol): _text(reason) or "no reason given" for symbol, reason in vetoes.items()},
                    "unreviewed": [str(symbol) for symbol in self.reply.get("unreviewed") or ()]}
        except (ArenaError, TypeError) as error:
            return {**empty, "error": f"invalid_reply: {_text(error, 80)}", "api_spend": spend}


def _hook_request(experiment_id, book, reply, snapshot) -> dict:
    """What a hook sees: its own copy of the snapshot and of the plan. It never gets a database handle or a book."""
    entries, positions, described = [], {}, book.describe()
    if book.config["news_rag_enabled"]:
        entries = [entry for entry in reply.entries if entry["sleeve"] != DEFENSIVE]
    if book.config["target_advisor_enabled"]:
        leaving = book.waiting_exits.keys() | {order["symbol"] for order in reply.exits}
        for symbol, held in book.positions.items():
            if held["target"] and symbol not in leaving:
                positions[symbol] = {**described[symbol], "target": held["target"], "current_price": held["mark"],
                                     "horizon": held["profile"]["horizon"], "bars_held": held["state"]["bars_held"],
                                     "target_adjustments": held["target_adjustments"]}
    inputs = snapshot.inputs()
    return copy.deepcopy({"experiment_id": experiment_id, "run_id": book.run_id, "label": book.label,
                          "config": book.config, "regime": reply.regime, "entries": entries, "positions": positions}) \
        | {"as_of_utc": stamp(inputs.pop("as_of")), **inputs, "quotes_by_symbol": copy.deepcopy(snapshot.quotes)}


def _apply_review(book, reply, review, snapshot) -> _Reply:
    """The plan after the review. Buys that were not reviewed do not happen; exits are untouched."""
    entries = []
    for entry in reply.entries:
        symbol = entry["symbol"]
        if entry["sleeve"] == DEFENSIVE or not book.config["news_rag_enabled"]:
            entries.append(entry)
        elif review["status"] != "ok" or symbol in review["unreviewed"]:
            book.skip(symbol, "review_unavailable" if review["status"] == "ok" else f"review_{review['status']}")
        elif symbol in review["vetoes"]:
            book.skip(symbol, f"vetoed: {review['vetoes'][symbol]}")
        else:
            entries.append(entry)
    if book.config["target_advisor_enabled"]:
        for symbol, proposal in review["targets"].items():
            held = book.positions.get(symbol)
            if held and held["target"] and snapshot.sell_price(symbol) is not None:
                review.setdefault("target_results", {})[symbol] = _adjust_target(held, proposal, snapshot)
    return replace(reply, entries=entries)


def _adjust_target(held, proposal, snapshot) -> dict:
    """One proposed target inside the hard bounds of exits.TargetAdjustmentPolicy. Stops are out of its reach."""
    horizon = held["profile"]["horizon"]
    outcome = exits.apply_target_adjustment(
        entry_price=held["entry_price"], current_target=held["target"], proposed_target=proposal.get("proposed_target"),
        current_price=held["mark"], atr=held["atr"], initial_risk_per_unit=held["initial_risk"], side="long",
        rationale=_text(proposal.get("rationale")), now=snapshot.as_of, history=held["target_adjustments"],
        policy=exits.target_adjustment_policy(horizon), horizon=horizon,
        cost_allowance=2 * costs.fill_friction(held["symbol"], held["entry_price"], snapshot.as_of))
    if outcome["applied"]:
        held["target"] = outcome["new_target"]
        held["target_adjustments"].append(outcome)
    return {key: outcome[key] for key in ("applied", "code", "old_target", "new_target")}


def _spent_today(book, day) -> float:
    return book.spend_day[1] if book.spend_day[0] == day else 0.0


def _review_all(experiment_id, plans, hook, snapshot, timeout) -> dict:
    """{run id: review} of the challengers with something to review. All hooks run side by side under one deadline."""
    day, reviews, calls = snapshot.as_of.astimezone(EASTERN).date().isoformat(), {}, []
    for book, reply in plans:
        if not book.config["ai_enabled"]:
            continue
        nothing = {"error": None, "api_spend": 0.0, "vetoes": {}, "unreviewed": [], "targets": {}, "ms": 0.0}
        request = _hook_request(experiment_id, book, reply, snapshot)
        if not request["entries"] and not request["positions"]:
            reviews[book.run_id] = {**nothing, "status": "not_needed"}
            continue
        book.reviews["needed"] += 1
        if hook is None:
            reviews[book.run_id] = {**nothing, "status": "unavailable"}
        elif _spent_today(book, day) >= book.config["daily_api_spend_cap"]:
            reviews[book.run_id] = {**nothing, "status": "spend_cap"}
        else:
            calls.append(_HookCall(book, hook, request))
    deadline = perf_counter() + timeout
    for call in calls:
        review, book = call.result(deadline), call.book
        reviews[book.run_id] = {**review, "ms": call.milliseconds}
        book.spend_day = [day, _spent_today(book, day) + review["api_spend"]]
        book.api_spend += review["api_spend"]
    for book, _ in plans:
        status = reviews.get(book.run_id, {}).get("status", "not_needed")
        book.reviews["failed"] += (status not in ("ok", "not_needed") or
                                   bool(reviews.get(book.run_id, {}).get("incomplete")))
        book.reviews["timed_out"] += status == "timeout"
    return reviews


def tier2_hook(db_path, *, ask=None, retriever=None):
    """A ready-made hook for the ``news_rag`` and ``target_advisor`` presets. It makes paid model calls, so nothing uses
    it unless the caller passes it to ``step_experiment``.

    Buys: the local news up to ``as_of_utc`` (backend/rag_context.py) goes to the existing ``held_news`` task; a material
    adverse verdict is a veto. Without archived news there is nothing to judge and Python's decision stands. Targets: the
    existing ``profit_target`` task. Both run on the shared router with its routes and daily spend cap.
    ``ask`` has the signature of ``ai_router.ask_json``, ``retriever`` the one of ``rag_context.retrieve_context``."""
    from . import news_watch, target_advisor
    if retriever is None:
        try:
            from .rag_context import retrieve_context as retriever
        except ImportError as error:
            raise ArenaError(f"The local news retriever is not available in this checkout ({error}).") from None
    ask = ask or ai_router.ask_json

    async def review(news, targets):
        import asyncio
        requests = [ask(news_watch.TASK, instructions=news_watch.INSTRUCTIONS, payload=payload,
                        schema=news_watch.HeldVerdict) for payload in news.values()]
        requests += [ask("profit_target", instructions=target_advisor.INSTRUCTIONS, payload=payload,
                         schema=target_advisor.TargetRecommendation) for payload in targets.values()]
        return await asyncio.gather(*requests, return_exceptions=True)

    def hook(request):
        news, targets = {}, {}
        for entry in request["entries"]:
            found = retriever(db_path, symbol=entry["symbol"], as_of_utc=request["as_of_utc"])
            if found["articles"]:
                news[entry["symbol"]] = {"symbol": entry["symbol"], "side": "long", "horizon": "swing", "headlines": "\n".join(
                    f"- [{item['published_utc']}] {item['title']}: {item['snippet']}" for item in found["articles"])}
        for symbol, held in request["positions"].items():
            policy = exits.target_adjustment_policy(held["horizon"])
            if len(held["target_adjustments"]) < policy.max_adjustments:
                price, unit = held["current_price"], held["initial_risk"]
                targets[symbol] = {
                    "symbol": symbol, "horizon": held["horizon"], "instrument": "stock", "side": "long",
                    "entry_price": held["entry_price"], "current_price": price, "current_target": held["target"],
                    "initial_target": (held["target_adjustments"] or [{"initial_target": held["target"]}])[0]["initial_target"],
                    "stop_loss": held["stop_price"], "atr": held["atr"],
                    "r_multiple_open": round((price - held["entry_price"]) / unit, 3) if unit else None,
                    "regime": request["regime"], "bars_held": held["bars_held"],
                    "adjustments_used": len(held["target_adjustments"]), "max_adjustments": policy.max_adjustments}
        answer = {"vetoes": {}, "unreviewed": [], "targets": {}, "api_spend": 0.0}
        if not news and not targets:
            return answer
        for index, (symbol, result) in enumerate(zip([*news, *targets], ai_router.run_sync(review(news, targets)))):
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            answer["api_spend"] += getattr(result, "est_cost_usd", 0.0)
            output = getattr(result, "output", None)
            if output is None:
                answer["incomplete"] = True
            if index < len(news):
                if output is None:
                    answer["unreviewed"].append(symbol)
                elif output.material and output.effect == "adverse":
                    answer["vetoes"][symbol] = f"material adverse news ({output.reason})"
            elif output is not None and output.action == "adjust":
                answer["targets"][symbol] = {"proposed_target": output.proposed_target, "rationale": output.rationale}
        return answer
    return hook


# --------------------------------------------------------------------------- one synchronized step

def _load(db_path, experiment_id):
    """(books with the Champion first, time of the last step)."""
    with _reader(db_path) as connection:
        row = connection.execute("SELECT * FROM arena_experiments WHERE id=?", (experiment_id,)).fetchone()
        if row is None:
            raise NotFound("Arena experiment not found.")
        if row["status"] != RUNNING:
            raise ArenaError("This arena experiment is not running.")
        books, times = [], set()
        for run in _runs(connection, experiment_id):
            point = _latest(connection, run["id"])
            state = json.loads(point["metrics_json"])["state"]
            books.append(_Book(run["id"], run["role"], run["label"], run["config"], run["initial_cash"], **state))
            times.add(point["as_of_utc"])
    if [book.role for book in books].count(CHAMPION) != 1 or books[0].role != CHAMPION or len(times) != 1:
        raise ArenaError("The runs of this arena experiment are inconsistent.")
    if books[0].config != json.loads(row["champion_config_json"]):
        raise ArenaError("The Champion's configuration changed after the experiment started; it must stay frozen.")
    return books, times.pop()


def _evaluate(book, evaluator, snapshot):
    started = perf_counter()
    try:
        reply = evaluator(**snapshot.inputs(), equity=book.equity, cash=book.cash, open_positions=book.describe(),
                          working_buy_risk=0.0, config=copy.deepcopy(book.config))      # waiting buys were just filled
        return _parse_reply(reply, book.positions)
    finally:
        book.evaluator_ms = (perf_counter() - started) * 1000


def step_experiment(db_path, experiment_id, *, as_of_utc, bars_by_symbol, quotes_by_symbol, event_statuses=None,
                    adverse_news=None, evaluator=None, challenger_hook=None,
                    hook_timeout_seconds=HOOK_TIMEOUT_SECONDS) -> dict:
    """Advance every book of a running experiment by one step on one frozen snapshot. See the module docstring.

    ``challenger_hook(request) -> {"vetoes": {symbol: reason}, "unreviewed": [symbol], "targets": {symbol:
    {"proposed_target", "rationale"}}, "api_spend": dollars}`` is called for challengers with an AI flag, at most once per
    step and challenger and only when there is something to review. It may block for ``hook_timeout_seconds``, so call
    this function from a worker thread and never from the Tier-1 loop."""
    experiment_id, as_of = str(experiment_id), _moment(as_of_utc)
    at = stamp(as_of)
    books, previous = _load(db_path, experiment_id)
    if "variant" in books[0].config:
        raise ArenaError("Frozen comparisons are stepped only by the Arena runner.")
    if at <= previous:
        raise ArenaError(f"This step is not after the last recorded one ({previous}).")
    snapshot = _Snapshot(as_of, bars_by_symbol, quotes_by_symbol, event_statuses, adverse_news)
    evaluator, champion = evaluator or _default_evaluator(), books[0]

    replies, errors = {}, {}
    for book in books:
        book.protect(snapshot)
        book.execute(snapshot)
        book.mark(snapshot)
        try:
            replies[book.run_id] = _evaluate(book, evaluator, snapshot)
        except Exception as error:              # a challenger's fault stays its own; the Champion's ends the step
            if book.role == CHAMPION:
                raise
            log.warning("Arena evaluator failed for run %s (%s).", book.run_id, type(error).__name__)
            errors[book.run_id] = f"{type(error).__name__}: {_text(error)}"
            book.evaluator_failures += 1
    champion.decide(replies[champion.run_id], snapshot)       # settled before any hook starts

    reviews = _review_all(experiment_id, [(book, replies[book.run_id]) for book in books[1:] if book.run_id in replies],
                          challenger_hook, snapshot, hook_timeout_seconds)
    for book in books[1:]:
        if reply := replies.get(book.run_id):
            review = reviews.get(book.run_id)
            book.decide(_apply_review(book, reply, review, snapshot) if review else reply, snapshot)
    for book in books:
        book.mark(snapshot)
    for book in books[1:]:
        if book.run_id in errors:
            for position_id in champion.opened:
                book.skip(champion._own(position_id)["symbol"], "evaluator_failed")
        book.compare(champion, as_of)

    points = []
    for book in books:
        review = reviews.get(book.run_id, {})
        latency = book.evaluator_ms + review.get("ms", 0.0)
        book.decisions += 1
        book.latency_ms += latency
        reply = replies.get(book.run_id)
        points.append((book, {
            "snapshot_id": snapshot.id, "decision_ms": round(latency, 3), "evaluator_ms": round(book.evaluator_ms, 3),
            "regime": reply and reply.regime, "evaluator_error": errors.get(book.run_id),
            "hook": {key: review[key] for key in ("status", "error", "api_spend", "target_results") if key in review} or None,
            "executed_trades": book.fills, "skipped_decisions": book.skips, "unpriced": book.unpriced}))
    with transaction(db_path) as connection:
        # The hooks may have taken seconds: another step or a stop in the meantime makes this one obsolete.
        row = connection.execute("SELECT status FROM arena_experiments WHERE id=?", (experiment_id,)).fetchone()
        if row is None or row["status"] != RUNNING or _latest(connection, champion.run_id)["as_of_utc"] != previous:
            raise ArenaError("The experiment was stopped or stepped by someone else; this step was not recorded.")
        for book, metrics in points:
            _insert_point(connection, book, at, metrics)
    return {"experiment_id": experiment_id, "as_of_utc": at, "snapshot_id": snapshot.id, "runs": [
        {"run_id": book.run_id, "role": book.role, "label": book.label, "equity": book.equity, "cash": book.cash,
         "positions_value": book.positions_value, **metrics} for book, metrics in points]}


# --------------------------------------------------------------------------- the report

LIMITATIONS = (
    "Fills are simulated from quotes with modeled slippage. No order was sent, so queue position and market impact are unknown.",
    "An answer from a model arrives after the snapshot it saw. Compare an AI challenger with the delayed_python control to "
    "separate waiting from judgment.",
    "Skipped winners and avoided losses use the Champion's own trade and size. They do not add up to the difference "
    "between the books, because a skipped trade frees cash and risk for later ones; use the paired returns for that.",
    "A review that timed out may have cost money that is not known and not included in the API spend.",
    "Daily figures use the last step of each trading day in New York. Taxes and interest on cash are not included.",
)


def _daily(rows, started) -> dict:
    """{trading day: (equity, API spend so far)} from the last point of each session date, without the starting point."""
    days = {}
    for row in rows:
        if row["as_of_utc"] != started:
            day = _moment(row["as_of_utc"]).astimezone(EASTERN).date()
            if session_bounds(day):
                days[day] = (row["equity"], row["api_spend"])
    return days


def _summary(run, rows, daily, state, latencies) -> dict:
    steps = rows[1:]                       # the first point is the starting balance
    cash, equity = run["initial_cash"], rows[-1]["equity"]
    ratios = daily_ratio_metrics([value for value, _ in daily.values()], cash)
    exposure = [row["open_stop_risk_pct"] * 100 for row in steps]
    latencies = sorted(latencies)
    return {"steps": len(steps), "trading_days": len(daily), "initial_cash": cash, "ending_equity": equity,
            "net_pnl": equity - cash, "total_return_pct": 100 * (equity / cash - 1),
            "max_drawdown_pct": 100 * max(row["drawdown_pct"] for row in rows),
            "sharpe": ratios["daily_sharpe"], "sortino": ratios["daily_sortino"],
            "risk_free_annual_rate": ratios["daily_risk_free_annual_rate"],
            "turnover_dollars": rows[-1]["turnover"],
            "turnover_ratio": rows[-1]["turnover"] / (math.fsum(row["equity"] for row in rows) / len(rows)),
            "trading_costs": state["trading_costs"], "closed_trades": state["closed_trades"],
            "average_open_stop_risk_pct": math.fsum(exposure) / len(exposure) if exposure else None,
            "peak_open_stop_risk_pct": max(exposure, default=None), "api_spend": rows[-1]["api_spend"],
            "mean_decision_ms": state["latency_ms"] / state["decisions"] if state["decisions"] else None,
            "p95_decision_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
            "reviews": state["reviews"], "evaluator_failures": state["evaluator_failures"]}


def _paired(champion, challenger, summary, cash) -> dict:
    """Challenger minus Champion on the days both have, before and after the challenger's API spend."""
    before, gross, net = (cash, 0.0), [], []
    theirs_before = cash
    for day in sorted(champion.keys() & challenger.keys()):
        (mine, spend), theirs = challenger[day], champion[day][0]
        if before[0] <= 0 or theirs_before <= 0:
            break                              # an empty book has no return
        base = theirs / theirs_before
        gross.append(mine / before[0] - base)
        net.append((mine - (spend - before[1])) / before[0] - base)
        before, theirs_before = (mine, spend), theirs
    count = len(net)
    mean = math.fsum(net) / count if count else None
    deviation = math.sqrt(math.fsum((value - mean) ** 2 for value in net) / (count - 1)) if count >= 2 else 0.0
    measured = deviation > 1e-15
    delta = summary["challenger"]["net_pnl"] - summary["champion"]["net_pnl"]
    spend = summary["challenger"]["api_spend"] - summary["champion"]["api_spend"]
    return {"matched_days": count, "mean_daily_diff_bps": 1e4 * math.fsum(gross) / count if count else None,
            "mean_daily_diff_net_of_api_bps": None if mean is None else 1e4 * mean,
            "t_stat": mean / deviation * math.sqrt(count) if measured else None,
            "information_ratio": mean / deviation * math.sqrt(252) if measured else None,
            "win_day_rate_pct": 100 * sum(value > 1e-12 for value in net) / count if count else None,
            "drawdown_improvement_pct_points":
                summary["champion"]["max_drawdown_pct"] - summary["challenger"]["max_drawdown_pct"],
            "net_pnl_delta": delta, "incremental_api_spend": spend, "cost_adjusted_net_delta": delta - spend}


def _divergence(state) -> dict:
    """Closed counterfactuals, the open ones at their last mark, and both together."""
    marked, total = _tallies(), copy.deepcopy(state["tallies"])
    for item in state["divergences"]:
        _count(marked, item)
        _count(total, item)
    return {**total, "closed": state["tallies"], "open_at_mark": marked, "open": state["divergences"],
            "recent": state["recent"]}


def _recommend(challenger, paired, config, forward=None) -> dict:
    """A reading aid for a person. Every check is shown, and no result of it starts anything."""
    days, difference = paired["matched_days"], paired["mean_daily_diff_net_of_api_bps"]
    improvement, reviews = paired["drawdown_improvement_pct_points"], challenger["reviews"]
    checks = [{"id": "matched_days", "passed": days >= MIN_MATCHED_DAYS,
               "detail": f"{days} matched trading days; at least {MIN_MATCHED_DAYS} are needed."}]
    if challenger["evaluator_failures"]:
        checks.append({"id": "evaluator", "passed": False, "detail": "Evaluator failures invalidate this comparison."})
    if forward is not None:
        # The final research review joins this independent forward result to
        # historical scorecards. Requiring its result here would be circular.
        from . import arena_runner
        evidence = forward.get("forward_checks", {})
        checks.extend([
            {"id": "counted_close", "passed": not forward.get("ends_on_outage"),
             "detail": "A review requires a complete final session."},
            {"id": "forward_coverage", "passed": evidence.get("coverage") is True,
             "detail": "Closing marks and corporate actions must be complete, with at most "
                       f"{arena_runner.ALLOWED_GAPS} incomplete sessions per {arena_runner.GAP_SESSIONS} counted ones."},
            {"id": "forward_sessions", "passed": evidence.get("matched_days") is True and days >= 126,
             "detail": "126 full matched sessions are required. The first 20 are preliminary."},
            {"id": "forward_return", "passed": evidence.get("ahead_of_spy") is True,
             "detail": "The book must finish ahead of dividend-reinvested SPY."},
            {"id": "forward_drawdown", "passed": evidence.get("drawdown") is True,
             "detail": "Drawdown must stay within the SPY and absolute limits."},
        ])
    if config["ai_enabled"]:
        answered = reviews["needed"] - reviews["failed"]
        checks.append({"id": "reviews_answered", "passed": reviews["needed"] > 0 and
                       answered >= MIN_REVIEW_COVERAGE * reviews["needed"],
                       "detail": f"{answered} of {reviews['needed']} reviews were answered; at least "
                                 f"{MIN_REVIEW_COVERAGE:.0%} are needed to judge the model."})
    enough = all(check["passed"] for check in checks)
    checks += [{"id": "positive_net_difference", "passed": difference is not None and difference > 0,
                "detail": "No matched day yet." if difference is None else
                f"Average daily difference after API spend: {difference:+.2f} bps."},
               {"id": "drawdown_not_worse", "passed": improvement >= -1e-9,
                "detail": f"Maximum drawdown {abs(improvement):.2f} percentage points "
                          f"{'worse' if improvement < -1e-9 else 'better' if improvement > 1e-9 else 'apart'} than the "
                          "Champion's."}]
    cautions = []
    if paired["t_stat"] is None or abs(paired["t_stat"]) < 2:
        cautions.append("The daily difference is not distinguishable from chance (|t| below 2).")
    if challenger["evaluator_failures"]:
        cautions.append(f"The challenger's evaluator failed in {challenger['evaluator_failures']} steps.")
    return {"recommendation": "insufficient_data" if not enough else
            "ready_for_human_review" if all(check["passed"] for check in checks) else "hold_champion",
            "autonomous_promotion_allowed": False, "checks": checks,
            "reasons": [check["detail"] for check in checks if not check["passed"]], "cautions": cautions}


def _forward_series(connection, row, runs, states):
    """Read one row per regular close, never the full intraday point archive."""
    from . import arena_runner, benchmark
    meta = arena_runner.metadata(row)
    errors = list(meta["coverage_errors"])
    if row["health"] == "blocked":
        errors.append("The comparison worker is blocked.")
    if any(s["evaluator_failures"] for s in states.values()):
        errors.append("An evaluator failed during the comparison.")
    cash = runs[0]["initial_cash"]
    if (meta["code_signature"] != arena_runner.CODE_SIGNATURE or
            row["version"] != arena_runner.VERSION or row["signature"] != arena_runner._signature(meta["symbols"], cash)
            or [(r["role"], r["label"], r["config"]) for r in runs] != arena_runner._runs()
            or any(r["initial_cash"] != cash for r in runs)):
        errors.append("Frozen comparison signature or version mismatch.")
    ledger = None
    points = {r["id"]: [] for r in runs}
    for close in connection.execute("""SELECT * FROM arena_session_closes WHERE experiment_id=?
                                       ORDER BY session LIMIT 6001""", (row["experiment_id"],)):
        marks = json.loads(close["books_json"])
        issues = json.loads(close["errors_json"]) + json.loads(close["action_errors_json"])
        if any(mark.get("code_signature") != meta["code_signature"] for mark in marks.values()):
            issues.append("Closing evidence has a missing or different code signature.")
        if any(mark.get("spy_dividend_corrected") for mark in marks.values()):
            meta.setdefault("spy_dividend_corrections", []).append(close["session"])
        # An allowed outage is not counted, but its result and any SPY dividend of that day stay in both series.
        gap = close["session"] in meta["incomplete_sessions"] and arena_runner.only_outages(issues)
        if issues and not gap or set(marks) != set(points):
            errors.extend(issues or ["Unmatched closing books."])
            continue
        if ledger is None:
            ledger = benchmark.SpyLedger(cash, close["spy_open"])
        spy, price = ledger.mark(close["session"], close["spy_close"],
                                 dividend=close["dividend"], split=close["split"])
        for key, mark in marks.items():
            points[key].append({**mark, "date": close["session"], "spy_equity": spy, "spy_price_equity": price,
                                "counted": not gap})
    count = sum(point["counted"] for point in points[runs[0]["id"]])
    if count != meta["valid_sessions"]:
        errors.append("Closing evidence does not match the worker's session count.")
    meta["coverage_errors"] = list(dict.fromkeys(errors))
    return meta, points, {key: benchmark.report(values, cash, coverage_errors=meta["coverage_errors"], forward=True)
                          for key, values in points.items()}


def _closing_summary(run, points, state, latencies):
    """Legacy summary fields on synchronized closes. The benchmark already includes API spend."""
    peak = run["initial_cash"]
    rows = [dict(equity=peak, api_spend=0., drawdown_pct=0., turnover=0., open_stop_risk_pct=0.)]
    daily = {}
    for mark in points:
        peak = max(peak, mark["equity"])
        gross = mark["equity"] + mark["api_spend"]
        daily[mark["date"]] = (gross, mark["api_spend"])
        rows.append(dict(mark, equity=gross, drawdown_pct=1 - mark["equity"] / peak))
    return _summary(run, rows, daily, state, latencies), daily


def build_arena_report(db_path, experiment_id) -> dict:
    """The offline comparison of one experiment. It reads the stored points only and changes nothing."""
    results, forward, metadata = [], {}, None
    with _reader(db_path) as connection:
        connection.execute("BEGIN")                                    # one consistent view of all runs
        row = connection.execute("SELECT * FROM arena_experiments WHERE id=?", (str(experiment_id),)).fetchone()
        if row is None:
            raise NotFound("Arena experiment not found.")
        runs = _runs(connection, row["id"])
        states = {r["id"]: json.loads(_latest(connection, r["id"])["metrics_json"])["state"] for r in runs}
        comparison = connection.execute("""SELECT c.*, e.status FROM arena_comparisons c JOIN arena_experiments e
                                           ON e.id=c.experiment_id WHERE c.experiment_id=?""", (row["id"],)).fetchone()
        if comparison:
            metadata, points, forward = _forward_series(connection, comparison, runs, states)
        for run in runs:
            latencies = [value for value, in connection.execute(
                """SELECT json_extract(metrics_json, '$.decision_ms') FROM arena_equity_points WHERE arena_run_id=?
                   ORDER BY as_of_utc DESC LIMIT ?""", (run["id"], LATENCY_SAMPLE)) if value is not None]
            state = states[run["id"]]
            if comparison:
                summary, daily = _closing_summary(run, points[run["id"]], state, latencies)
            else:
                rows = connection.execute("""SELECT as_of_utc, equity, drawdown_pct, open_stop_risk_pct, turnover, api_spend
                                             FROM arena_equity_points WHERE arena_run_id=? ORDER BY as_of_utc""",
                                          (run["id"],)).fetchall()
                daily = _daily(rows, row["started_at"])
                summary = _summary(run, rows, daily, state, latencies)
            results.append((run, summary, daily, state))
    experiment = _experiment(row)
    (champion, base, base_daily, _), challengers = results[0], []
    for run, summary, daily, state in results[1:]:
        paired = _paired(base_daily, daily, {"champion": base, "challenger": summary}, run["initial_cash"])
        challengers.append({"run_id": run["id"], "label": run["label"], "config": run["config"], "metrics": summary,
                            "paired": paired, "divergence": _divergence(state),
                            "promotion": _recommend(summary, paired, run["config"], forward.get(run["id"])),
                            **({"benchmark": forward[run["id"]]} if comparison else {})})
    verdicts = [item["promotion"]["recommendation"] for item in challengers]
    overall = next((name for name in ("ready_for_human_review", "hold_champion") if name in verdicts), "insufficient_data")
    ready = [item["label"] for item in challengers if item["promotion"]["recommendation"] == "ready_for_human_review"]
    cautions = [f"{len(challengers)} challengers were compared at once; the best of several can lead by chance."] \
        if len(challengers) > 1 else []
    return {"experiment": experiment, "units": "Fields ending in _pct are percent, _bps are basis points, money is in dollars.",
            "champion": {"run_id": champion["id"], "label": champion["label"], "config": champion["config"], "metrics": base,
                         **({"benchmark": forward[champion["id"]]} if comparison else {})},
            **({"comparison": metadata} if comparison else {}),
            "challengers": challengers,
            "promotion": {"recommendation": overall, "autonomous_promotion_allowed": False, "ready_challengers": ready,
                          "reasons": [f"{item['label']}: {reason}" for item in challengers
                                      for reason in item["promotion"]["reasons"]], "cautions": cautions},
            "limitations": list(LIMITATIONS) if not comparison else [LIMITATIONS[0], LIMITATIONS[2],
                "Only complete trading sessions count. The few allowed incomplete ones stay in the returns. Intraday protection "
                "uses sampled quotes. No automatic promotion is possible."]}
