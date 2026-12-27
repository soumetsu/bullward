"""Fast historical behavioral replay: the multi-sleeve allocator stepped over cached Schwab daily bars.

Opt-in research, never part of live trading. It answers how allocation, stops, the stop-risk cap and the defensive
rotation behaved in past markets. It does not predict profit (see DISCLAIMER).

Timing, chosen so that nothing uses the future:
* The evaluator sees a session only after its close: bars, news and verdicts stamped at or before that close.
* Its exits and entries fill at the next open of the symbol, at the open price less friction. An order without a next
  bar waits (exits) or lapses (entries).
* From the entry session on, every bar is checked for the hard, break-even and trailing stop with backend/exits.py. The
  stop is checked first, an open through it fills at that open, and a stop moved by a bar protects only later bars.
  Scale-outs, targets and signal exits belong to the evaluator and are never taken intrabar.
* The event blackout is checked for the session in which an entry would fill, so the 2-trading-day rule holds there.
* Signal exits wait for the 24-hour minimum hold. Stops, adverse news and exits that the evaluator marks with
  ``override_min_hold`` do not.

Evaluator contract (backend/multi_sleeve.py, imported only when no evaluator is given): ``evaluator(as_of=, bars_by_symbol=,
equity=, cash=, open_positions=, working_buy_risk=, config=, event_statuses=, adverse_news=)``. ``open_positions`` gives
per symbol the whole-share quantity, ``initial_risk`` in dollars per share, the current ATR(14) and ISO times.
``adverse_news`` holds a symbol only while bad news is active for it. All ``*_pct`` values and ``target_weight`` are
fractions of equity. ``defensive_allocation`` names the whole target holding of one fund: only the difference to the
held shares is traded, and an entry for the same fund is then ignored. A reply with another shape raises ReplayError;
nothing is guessed.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
import math
import sqlite3

from . import event_calendar, exits, news_store, universe
from .backtest import BacktestRequest, atr_series, daily_ratio_metrics, max_drawdown
from .costs import MODES as COST_MODES, CostProfile, resolve_profiles
from .horizons import to_engine_bars
from .timeframes import session_bounds

DISCLAIMER = ("This replay shows how allocation, stops, risk caps and defensive rotation behaved on past daily bars. It is "
              "not a forecast and no guarantee of future profit.")
LIMITATIONS = (
    "Today's ticker list is applied to the past, so companies that failed or were delisted are missing (survivorship bias).",
    "Daily bars do not show the order of prices inside a day; the stop is always assumed to come first.",
    "Prices are split-adjusted without dividends or interest, so SGOV, SHY and dividend payers earn less here than in reality.",
    "Idle cash earns nothing. Taxes are not deducted.",
    "News acts only where the archive holds verdicts or sentiment for that date.",
)
RISK_LEVELS = ("conservative", "balanced", "aggressive")
SYMBOL_PRESETS = ("multi_sleeve", "curated", "spy_qqq")
NEWS_MODES = ("verdicts", "sentiment", "off")
REGIMES = ("risk_on", "cautious", "risk_off")
DEFENSIVE = "defensive"
SLEEVES = ("momentum", "mean_reversion", DEFENSIVE)
OVERRIDING_REASONS = ("hard_stop", "trailing_stop", "break_even_stop", "adverse_news")
LOOKBACK_BARS = 420                    # sessions the evaluator sees: 12 months plus the 200-day trend and a margin
WARMUP = timedelta(days=LOOKBACK_BARS * 7 // 5 + 40)
ATR_PERIOD = 14
MIN_HOLD = timedelta(hours=24)
ADVERSE_FOR = timedelta(hours=72)      # how long one bad verdict or article counts; it spans a weekend
MIN_NEGATIVE_ARTICLES = 2
MIN_CAGR_DAYS = 180                    # a shorter run is not annualized
MAX_WORKERS = 16
_SEC_FEE, _TAF, _TAF_MAX = (BacktestRequest.model_fields[name].default
                            for name in ("sec_fee_per_million", "taf_per_share", "taf_max"))
_EPS = 1e-9


class ReplayError(ValueError):
    """The replay cannot run honestly: missing data, a missing evaluator or a reply outside the contract."""


@dataclass(frozen=True)
class Scenario:
    name: str = "balanced"
    risk: str = "balanced"
    overrides: dict = field(default_factory=dict)      # passed to resolve_config
    starting_equity: float = 100_000.0
    cost_mode: str = "default"                         # backend/costs.py profile
    cost_multiplier: float = 1.0                       # scales spread and slippage, for cost sensitivity
    news: str = "verdicts"                             # verdicts | sentiment (net negative archived articles) | off

    def __post_init__(self):
        if self.risk not in RISK_LEVELS:
            raise ValueError(f"risk must be one of {', '.join(RISK_LEVELS)}.")
        if self.news not in NEWS_MODES:
            raise ValueError(f"news must be one of {', '.join(NEWS_MODES)}.")
        if self.cost_mode not in COST_MODES:
            raise ValueError(f"cost_mode must be one of {', '.join(COST_MODES)}.")
        if not (math.isfinite(self.starting_equity) and self.starting_equity > 0):
            raise ValueError("starting_equity must be positive.")
        if not (math.isfinite(self.cost_multiplier) and self.cost_multiplier >= 0):
            raise ValueError("cost_multiplier must not be negative.")


@dataclass(frozen=True)
class ReplayData:
    """Everything a replay reads, loaded once. Workers get this copy and never open the database."""
    bars: dict[str, list[dict]]                        # engine bars, oldest first, warm-up included
    start: date
    end: date
    verdicts: dict[str, list[tuple[datetime, bool, dict]]] = field(default_factory=dict)   # (time, adverse, facts)
    articles: dict[str, list[tuple[datetime, str]]] = field(default_factory=dict)          # (time, sentiment)
    earnings: dict = field(default_factory=dict)
    missing: tuple[str, ...] = ()
    dropped_bars: int = 0


# --------------------------------------------------------------------------- loading (read-only)

def preset_symbols(preset: str) -> tuple[str, ...]:
    if preset == "spy_qqq":
        return tuple(universe.SPY_QQQ_SYMBOLS)
    if preset == "curated":
        return tuple(universe.CURATED_SYMBOLS)
    if preset == "multi_sleeve":
        symbols = getattr(universe, "MULTI_SLEEVE_SYMBOLS", None)
        if symbols is None:
            raise ReplayError("backend/universe.py has no multi_sleeve preset in this checkout.")
        return tuple(symbols)
    raise ValueError(f"The symbol preset must be one of {', '.join(SYMBOL_PRESETS)}.")


def load_data(db_path, symbols, *, years: float = 5, end: date | None = None) -> ReplayData:
    """Cached Schwab daily bars plus archived news for ``symbols``. Every read is indexed by symbol and read-only."""
    if not (math.isfinite(years) and years > 0):
        raise ValueError("years must be positive.")
    symbols = list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    with closing(news_store.reader(db_path)) as connection:
        if end is None:
            newest = [row[0] for symbol in symbols for row in connection.execute(
                "SELECT max(ts_ms) FROM history_bars WHERE symbol = ? AND interval = '1d' AND source = 'schwab'",
                (symbol,)) if row[0] is not None]
            if not newest:
                raise ReplayError("No cached Schwab daily bars for these symbols.")
            end = datetime.fromtimestamp(max(newest) / 1000, UTC).date()
        start = end - timedelta(days=round(years * 365.25))
        opening, closing_day = (datetime(day.year, day.month, day.day, tzinfo=UTC) for day in (
            start - WARMUP, end + timedelta(days=1)))
        bars, dropped = {}, 0
        for symbol in symbols:
            rows = [dict(row) for row in connection.execute(
                """SELECT ts_ms, open, high, low, close, volume FROM history_bars
                   WHERE symbol = ? AND interval = '1d' AND source = 'schwab' AND ts_ms >= ? AND ts_ms <= ?
                   ORDER BY ts_ms""",
                (symbol, int(opening.timestamp() * 1000), int(closing_day.timestamp() * 1000)))]
            bars[symbol] = [bar for bar in to_engine_bars(rows, "1d") if _day(bar) <= end]
            dropped += len(rows) - len(bars[symbol])
        verdicts, articles = _load_news(connection, symbols, opening, closing_day)
    traded = {symbol: series for symbol, series in bars.items() if series and _day(series[-1]) >= start}
    if not traded:
        raise ReplayError(f"No cached Schwab daily bars between {start} and {end}.")
    path = event_calendar.store_path(db_path)
    return ReplayData(traded, start, end, verdicts, articles,
                      event_calendar.load_earnings(path) if path else {},
                      tuple(symbol for symbol in symbols if symbol not in traded), dropped)


def _load_news(connection, symbols, opening, closing_day):
    """({symbol: verdicts}, {symbol: article sentiments}), each oldest first."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'news_verdicts'").fetchone():
        return {}, {}
    limits = news_store.cutoff(opening), news_store.cutoff(closing_day)
    verdicts, articles = {}, {}
    for symbol in symbols:
        rows = connection.execute("SELECT * FROM news_verdicts WHERE symbol = ? AND as_of_utc >= ? AND as_of_utc <= ? "
                                  "ORDER BY as_of_utc, id", (symbol, *limits)).fetchall()
        found = []
        for row in map(news_store.verdict, rows):
            if row["context"].get("side") in (None, "long"):         # the replay holds long positions only
                bad = row["verdict"] == "adverse" and row["materiality"] == news_store.MATERIAL
                found.append((news_store.moment(row["as_of_utc"]), bad, {
                    "verdict": row["verdict"], "materiality": row["materiality"], "as_of_utc": row["as_of_utc"],
                    "summary": row["summary"], "source": "news_verdicts"}))
        if found:
            verdicts[symbol] = found
        tagged = connection.execute(
            """SELECT a.published_utc, t.sentiment FROM news_article_tickers t CROSS JOIN news_articles a
               WHERE t.symbol = ? AND a.id = t.article_id AND t.sentiment IS NOT NULL
                     AND a.published_utc >= ? AND a.published_utc <= ? ORDER BY a.published_utc""",
            (symbol, *limits)).fetchall()
        if tagged:
            articles[symbol] = [(news_store.moment(at), sentiment) for at, sentiment in tagged]
    return verdicts, articles


def _day(bar) -> date:
    return date.fromisoformat(bar["timestamp"][:10])     # the bar is stamped at the session open, the same UTC day


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- causal news

def adverse_at(data: ReplayData, symbol: str, as_of: datetime, mode: str) -> dict | None:
    """Bad news that is active for a long position at ``as_of``, or None. Later news is never looked at."""
    if mode == "verdicts":
        known = data.verdicts.get(symbol, ())
        index = bisect_right(known, as_of, key=lambda entry: entry[0])
        if index:
            at, bad, facts = known[index - 1]              # a newer verdict replaces the older one
            if bad and as_of - at <= ADVERSE_FOR:
                return dict(facts)
    elif mode == "sentiment":
        known = data.articles.get(symbol, ())
        first, last = (bisect_right(known, limit, key=lambda entry: entry[0]) for limit in (as_of - ADVERSE_FOR, as_of))
        counts = Counter(sentiment for _, sentiment in known[first:last])
        if counts["negative"] >= MIN_NEGATIVE_ARTICLES and counts["negative"] > counts["positive"]:
            return {"verdict": "adverse", "materiality": news_store.MATERIAL, "as_of_utc": _iso(known[last - 1][0]),
                    "summary": f"{counts['negative']} negative and {counts['positive']} positive articles.",
                    "source": "article_sentiment"}
    return None


# --------------------------------------------------------------------------- checking the evaluator's reply

def _number(item, key, where, *, optional=False):
    value = item.get(key)
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReplayError(f"{where}.{key} must be a finite number, not {value!r}.")
    return value


def _items(reply, key) -> list[dict]:
    items = reply.get(key)
    if not isinstance(items, list) or any(not isinstance(item, dict) or not item.get("symbol") for item in items):
        raise ReplayError(f"The evaluator's {key} must be a list of objects with a symbol.")
    return items


def _regime(reply) -> str:
    macro = reply.get("macro_regime")
    label = macro.get("label") if isinstance(macro, dict) else None
    if label not in REGIMES:
        raise ReplayError(f"macro_regime.label must be one of {', '.join(REGIMES)}, not {label!r}.")
    return label


def _whole(value, where) -> int:
    if value != int(value) or value < 0:
        raise ReplayError(f"{where} must be a whole number of shares, not {value!r}.")
    return int(value)


def _stop_profile(entry) -> exits.ExitProfile:
    """The entry's exit profile reduced to what the replay applies on each bar: the stops."""
    try:
        profile = exits.ExitProfile.from_dict(entry["exit_profile"])
    except (KeyError, TypeError, ValueError) as error:
        raise ReplayError(f"The exit profile of {entry['symbol']} is invalid: {error}") from None
    return replace(profile, scale_out=(), target_atr=None, signal_reversal=False, regime_exit=False, max_hold_bars=None,
                   flatten="none", event_exit="none")


# --------------------------------------------------------------------------- simulation

@dataclass
class _Position:
    symbol: str
    sleeve: str
    quantity: int
    entry_price: float                     # average fill price, friction included
    opened_at: datetime
    min_hold_until: datetime | None
    regime: str
    original_quantity: int
    risk_per_share: float | None = None
    profile: exits.ExitProfile | None = None
    state: exits.ExitState | None = None
    scaled_out: bool = False
    high_water: float = 0.0
    gross: float = 0.0                     # realized price moves between reference prices
    costs: float = 0.0
    proceeds: float = 0.0
    paid: float = 0.0

    @property
    def stop(self) -> float | None:
        return self.state.stop if self.state else None


class _Simulation:
    def __init__(self, data: ReplayData, scenario: Scenario, evaluator, config):
        self.data, self.scenario, self.evaluator, self.config = data, scenario, evaluator, config
        self.costs = resolve_profiles(data.bars, scenario.cost_mode)
        self.cash = float(scenario.starting_equity)
        self.positions: dict[str, _Position] = {}
        self.exits: dict[str, dict] = {}
        self.entries: list[dict] = []
        self.trades: list[dict] = []
        self.curve: list[dict] = []
        self.totals = {"spread_cost": 0.0, "slippage_cost": 0.0, "fees": 0.0}
        self.notional = 0.0
        self.counts = Counter()
        self.skipped, self.skipped_events, self.exit_reasons, self.event_checks = Counter(), Counter(), Counter(), Counter()
        self.reported_risk: list[tuple[float, float]] = []
        self.regime = None
        self.index = {symbol: {_day(bar): position for position, bar in enumerate(series)}
                      for symbol, series in data.bars.items()}
        self.atr = {symbol: atr_series(series, ATR_PERIOD, live_rules=True) for symbol, series in data.bars.items()}
        self.seen = {symbol: 0 for symbol in data.bars}            # bars up to and including the current session

    # ---- fills

    def _friction(self, symbol, price) -> tuple[float, float]:
        profile: CostProfile = self.costs[symbol]
        scale = self.scenario.cost_multiplier
        return (scale * max(profile.min_half_spread, price * profile.half_spread_bps / 10_000),
                scale * price * profile.slippage_bps / 10_000)

    def _charge(self, position, quantity, half, slip, fees):
        for name, value in (("spread_cost", half * quantity), ("slippage_cost", slip * quantity), ("fees", fees)):
            self.totals[name] += value
            position.costs += value

    def _sell(self, position, quantity, reference, at, reason):
        half, slip = self._friction(position.symbol, reference)
        price = max(reference - half - slip, 0.0)
        fees = quantity * price * _SEC_FEE / 1_000_000 + min(_TAF * quantity, _TAF_MAX)
        self._charge(position, quantity, half, slip, fees)
        self.cash += quantity * price - fees
        self.notional += quantity * reference
        position.proceeds += quantity * price - fees
        position.quantity -= quantity
        self.exit_reasons[reason] += 1
        if position.quantity:
            if position.state:
                position.state = replace(position.state, remaining_quantity=float(position.quantity))
            return
        net = position.proceeds - position.paid
        risked = position.risk_per_share and position.risk_per_share * position.original_quantity
        self.trades.append({
            "symbol": position.symbol, "sleeve": position.sleeve, "opened_at": _iso(position.opened_at),
            "closed_at": _iso(at), "quantity": position.original_quantity, "entry_price": position.entry_price,
            "exit_price": price, "reason": reason, "entry_regime": position.regime, "costs": position.costs,
            "net_pnl": net, "gross_pnl": net + position.costs, "r_multiple": net / risked if risked else None})
        del self.positions[position.symbol]
        self.exits.pop(position.symbol, None)

    def _buy(self, symbol, wanted, reference) -> tuple[int, float, float, float]:
        """(shares that the cash covers, fill price, half-spread, slippage)."""
        half, slip = self._friction(symbol, reference)
        price = reference + half + slip
        quantity = min(wanted, max(0, math.floor(self.cash / price + _EPS)))
        self.counts["entries_cut_by_cash"] += quantity < wanted
        self.cash -= quantity * price
        self.notional += quantity * reference
        return quantity, price, half, slip

    # ---- one session

    def _bar(self, symbol, day):
        position = self.index[symbol].get(day)
        return None if position is None else self.data.bars[symbol][position]

    def _open(self, day, opened):
        for symbol, order in list(self.exits.items()):
            bar, position = self._bar(symbol, day), self.positions[symbol]
            if bar is None:
                continue
            del self.exits[symbol]
            if not order["override"] and position.min_hold_until and opened < position.min_hold_until:
                self.counts["exits_held_back_by_minimum_hold"] += 1
                continue
            quantity = position.quantity if order["quantity"] is None else min(order["quantity"], position.quantity)
            if quantity:
                position.scaled_out |= order["reason"] == "scale_out"
                self._sell(position, quantity, bar["open"], opened, order["reason"])
        entries, self.entries = self.entries, []
        for entry in entries:
            bar = self._bar(entry["symbol"], day)
            if bar is None:
                self.counts["entries_without_a_next_bar"] += 1
            else:
                self._enter(entry, bar["open"], opened)

    def _enter(self, entry, reference, opened):
        symbol, sleeve = entry["symbol"], entry["sleeve"]
        held = self.positions.get(symbol)
        if held and (sleeve != DEFENSIVE or held.sleeve != DEFENSIVE):
            self.counts["entries_already_held"] += 1
            return
        profile = distance = None
        if sleeve != DEFENSIVE:
            distance, profile = _number(entry, "stop_distance", "entries[]"), _stop_profile(entry)
            if distance <= 0:
                raise ReplayError(f"entries[].stop_distance of {symbol} must be positive, not {distance!r}.")
            if distance >= reference:                      # the open gapped down so far that the stop would be below zero
                self.counts["entries_without_room_for_a_stop"] += 1
                return
        quantity, price, half, slip = self._buy(symbol, entry["quantity"], reference)
        if not quantity:
            return
        if held:
            held.entry_price = (held.entry_price * held.quantity + price * quantity) / (held.quantity + quantity)
            held.quantity += quantity
            held.original_quantity += quantity
            position = held
        else:
            floor = None if sleeve == DEFENSIVE else opened + MIN_HOLD
            asked = entry.get("min_hold_until")
            if asked is not None:
                floor = max(filter(None, (floor, news_store.moment(asked))))
            position = self.positions[symbol] = _Position(symbol, sleeve, quantity, price, opened, floor, self.regime,
                                                          quantity, distance, profile, high_water=price)
            if profile:
                position.state = exits.ExitState("long", price, float(quantity), float(quantity), distance,
                                                 price - distance, price)
        position.paid += quantity * price
        self._charge(position, quantity, half, slip, 0.0)
        self.counts["entries_filled"] += 1

    def _stops(self, day, closed):
        for position in list(self.positions.values()):
            bar = self._bar(position.symbol, day)
            if bar is None:
                continue
            position.high_water = max(position.high_water, bar["high"])
            if position.state is None:
                continue
            allowance = 2 * sum(self._friction(position.symbol, position.entry_price))
            actions, state = exits.step(position.profile, position.state, bar, {
                "atr": self.atr[position.symbol][self.index[position.symbol][day]], "cost_allowance_per_unit": allowance})
            if actions[-1].kind == "exit":
                reason = {"stop_loss": "hard_stop"}.get(actions[-1].reason, actions[-1].reason)
                self._sell(position, position.quantity, actions[-1].price, closed, reason)
            else:
                position.state = state

    def _price(self, symbol) -> float:
        return self.data.bars[symbol][self.seen[symbol] - 1]["close"]

    def _mark(self, day):
        values = {symbol: held.quantity * self._price(symbol) for symbol, held in self.positions.items()}
        equity = self.cash + sum(values.values())
        at_risk = sum(max(0.0, self._price(symbol) - held.stop) * held.quantity
                      for symbol, held in self.positions.items() if held.stop is not None)
        initial = sum(max(0.0, held.entry_price - held.stop) * held.quantity
                      for held in self.positions.values() if held.stop is not None)
        defensive = sum(value for symbol, value in values.items() if self.positions[symbol].sleeve == DEFENSIVE)
        self.curve.append({"date": day.isoformat(), "equity": equity, "cash": self.cash, "regime": self.regime,
                           "defensive_share": defensive / equity if equity > 0 else 0.0,
                           "invested_share": sum(values.values()) / equity if equity > 0 else 0.0,
                           "stop_risk": initial / equity if equity > 0 else 0.0,
                           "mark_to_stop_risk": at_risk / equity if equity > 0 else 0.0})
        return equity

    # ---- decisions

    def _evaluate(self, day, as_of, next_open, equity):
        data = self.data
        # A symbol without a bar today cannot be judged today, unless it is held.
        symbols = [symbol for symbol, count in self.seen.items()
                   if count and (symbol in self.positions or day in self.index[symbol])]
        statuses = {symbol: event_calendar.blackout_status(symbol, next_open, earnings_dates=data.earnings)
                    for symbol in symbols}
        self.event_checks.update(status["status"] for status in statuses.values())
        adverse = {symbol: found for symbol in symbols if (found := adverse_at(data, symbol, as_of, self.scenario.news))}
        self.counts["adverse_news_days"] += len(adverse)
        reply = self.evaluator(
            as_of=as_of,
            bars_by_symbol={symbol: data.bars[symbol][max(0, self.seen[symbol] - LOOKBACK_BARS):self.seen[symbol]]
                            for symbol in symbols},
            equity=equity, cash=self.cash,
            open_positions={symbol: self._describe(held) for symbol, held in self.positions.items()},
            working_buy_risk=0.0, config=self.config, event_statuses=statuses, adverse_news=adverse)
        if not isinstance(reply, dict):
            raise ReplayError("The evaluator must return an object.")
        self.regime = _regime(reply)
        self.reported_risk.append((_number(reply, "open_stop_risk_pct", "reply"),
                                   _number(reply, "stop_risk_cap_pct", "reply")))
        self._queue_exits(_items(reply, "exits"))
        self._queue_entries(_items(reply, "entries"), reply.get("defensive_allocation"))
        for item in _items(reply, "skipped"):
            self.skipped[str(item.get("reason") or "unknown")] += 1
            self.skipped_events[item.get("event_status")] += 1

    def _describe(self, held) -> dict:
        state = held.state
        return {"quantity": held.quantity, "entry_price": held.entry_price, "stop_price": held.stop,
                "high_water": state.high_water if state else held.high_water, "sleeve": held.sleeve,
                "opened_at": _iso(held.opened_at),
                "min_hold_until": held.min_hold_until and _iso(held.min_hold_until), "scaled_out": held.scaled_out,
                "break_even_active": bool(state and state.breakeven_done),
                "atr": self.atr[held.symbol][self.seen[held.symbol] - 1], "initial_risk": held.risk_per_share}

    def _queue_exits(self, items):
        for item in items:
            symbol = item["symbol"]
            if symbol not in self.positions:
                raise ReplayError(f"The evaluator closes {symbol}, which is not held.")
            quantity = _number(item, "quantity", "exits[]", optional=True)
            quantity = None if quantity is None else _whole(quantity, "exits[].quantity")
            reason = str(item.get("reason") or "unknown")
            order = {"quantity": quantity, "reason": reason,
                     "override": bool(item.get("override_min_hold")) or reason in OVERRIDING_REASONS}
            earlier = self.exits.get(symbol)
            # A full exit wins over a partial one; an exit still waiting for a bar keeps its place.
            if earlier is None or earlier["quantity"] is not None and quantity is None:
                self.exits[symbol] = order

    def _queue_entries(self, items, allocation):
        fund = None
        if allocation is not None:
            if not isinstance(allocation, dict) or not allocation.get("symbol"):
                raise ReplayError("defensive_allocation must be None or an object with a symbol.")
            fund = allocation["symbol"]
            target = _whole(_number(allocation, "quantity", "defensive_allocation"), "defensive_allocation.quantity")
            held = self.positions.get(fund)
            missing = target - (held.quantity if held else 0)
            if not self.seen.get(fund):
                self.counts["defensive_fund_without_bars"] += 1
            elif fund not in self.exits and missing > 0:
                self.entries.append({"symbol": fund, "sleeve": DEFENSIVE, "quantity": missing})
            elif fund not in self.exits and missing < 0:
                self.exits[fund] = {"quantity": -missing, "reason": "defensive_rebalance", "override": True}
        for item in items:
            symbol, sleeve = item["symbol"], item.get("sleeve")
            if sleeve not in SLEEVES:
                raise ReplayError(f"entries[].sleeve of {symbol} is {sleeve!r}.")
            if sleeve == DEFENSIVE and symbol == fund:
                continue
            if symbol not in self.data.bars:
                raise ReplayError(f"The evaluator buys {symbol}, which has no bars in this replay.")
            quantity = _whole(_number(item, "quantity", "entries[]"), "entries[].quantity")
            if quantity:
                self.entries.append({**item, "quantity": quantity})
        # Sleeve entries come before the cash fund, so the fund never takes the cash of a selected position.
        self.entries.sort(key=lambda entry: entry["sleeve"] == DEFENSIVE)

    def run(self) -> dict:
        days = sorted({day for index in self.index.values() for day in index})
        run_days = [day for day in days if self.data.start <= day <= self.data.end]
        if len(run_days) < 2:
            raise ReplayError("The replay needs at least two sessions with bars.")
        for symbol, series in self.data.bars.items():
            self.seen[symbol] = sum(_day(bar) < run_days[0] for bar in series)
        for position, day in enumerate(run_days):
            opened, closed = session_bounds(day)
            self._open(day, opened)
            self._stops(day, closed)
            for symbol, index in self.index.items():
                if day in index:
                    self.seen[symbol] = index[day] + 1
            equity = self._mark(day)
            if position + 1 < len(run_days):              # a decision after the last close could never fill
                self._evaluate(day, closed, session_bounds(run_days[position + 1])[0], equity)
        return self._report(run_days)

    # ---- report

    def _report(self, days) -> dict:
        start = self.scenario.starting_equity
        equities = [point["equity"] for point in self.curve]
        end, elapsed = equities[-1], (days[-1] - days[0]).days
        net, total_costs = end - start, sum(self.totals.values())
        gross = net + total_costs
        sleeve_trades = [trade for trade in self.trades if trade["sleeve"] != DEFENSIVE]
        wins = [trade["net_pnl"] for trade in sleeve_trades if trade["net_pnl"] > 0]
        losses = [trade["net_pnl"] for trade in sleeve_trades if trade["net_pnl"] < 0]
        multiples = [trade["r_multiple"] for trade in sleeve_trades if trade["r_multiple"] is not None]
        average = sum(equities) / len(equities)
        ratios = daily_ratio_metrics(equities, start)
        blocked = {kind: self.skipped_events[f"blocked_{kind}"] for kind in ("fomc", "earnings")}
        return {
            "scenario": {"name": self.scenario.name, "risk": self.scenario.risk, "overrides": dict(self.scenario.overrides),
                         "cost_mode": self.scenario.cost_mode, "cost_multiplier": self.scenario.cost_multiplier,
                         "news": self.scenario.news},
            "period": {"start": days[0].isoformat(), "end": days[-1].isoformat(), "sessions": len(days),
                       "symbols": sorted(self.data.bars), "symbols_without_bars": list(self.data.missing),
                       "dropped_bars": self.data.dropped_bars},
            "metrics": {
                "starting_equity": start, "ending_equity": end, "net_pnl": net, "return_pct": net / start * 100,
                "cagr_pct": ((end / start) ** (365.25 / elapsed) - 1) * 100 if elapsed >= MIN_CAGR_DAYS and end > 0 else None,
                "total_costs": total_costs, "costs": dict(self.totals),
                "cost_drag_pct": total_costs / abs(gross) * 100 if gross else None,
                "costs_pct_of_start": total_costs / start * 100,
                "max_drawdown_pct": max_drawdown([start, *equities])[1],
                "daily_sharpe": ratios["daily_sharpe"], "daily_sortino": ratios["daily_sortino"],
                "risk_free_annual_rate": ratios["daily_risk_free_annual_rate"],
                "closed_trades": len(sleeve_trades),
                "win_rate_pct": len(wins) / len(sleeve_trades) * 100 if sleeve_trades else None,
                "profit_factor": sum(wins) / -sum(losses) if losses else None,
                "expectancy_r": sum(multiples) / len(multiples) if multiples else None,
                "turnover": self.notional / average if average > 0 else None,
                "average_defensive_pct": 100 * sum(p["defensive_share"] for p in self.curve) / len(self.curve),
                "average_invested_pct": 100 * sum(p["invested_share"] for p in self.curve) / len(self.curve),
                "stop_risk_peak_pct": 100 * max(p["stop_risk"] for p in self.curve),
                "mark_to_stop_peak_pct": 100 * max(p["mark_to_stop_risk"] for p in self.curve),
                "evaluator_stop_risk_peak_pct": 100 * max(risk for risk, _ in self.reported_risk),
                "stop_risk_cap_pct": 100 * self.reported_risk[-1][1],
                "days_over_stop_risk_cap": sum(risk > cap + 1e-6 for risk, cap in self.reported_risk),
            },
            "blackout_skips": {**blocked, "total": sum(blocked.values()),
                               "calendar_unavailable": self.skipped_events["calendar_unavailable"]},
            "event_checks": dict(self.event_checks), "skips": dict(self.skipped), "exit_reasons": dict(self.exit_reasons),
            "counts": {key: value for key, value in self.counts.items() if value},
            "sleeves": self._sleeves(), "regimes": self._regimes(start),
            "open_at_end": [{"symbol": held.symbol, "sleeve": held.sleeve, "quantity": held.quantity,
                             "last_bar": self.data.bars[held.symbol][self.seen[held.symbol] - 1]["timestamp"][:10],
                             "unrealized_pnl": held.quantity * self._price(held.symbol) + held.proceeds - held.paid}
                            for held in self.positions.values()],
            "trades": self.trades, "curve": self.curve, "limitations": list(LIMITATIONS), "disclaimer": DISCLAIMER,
        }

    def _sleeves(self) -> dict:
        found = defaultdict(lambda: {"closed_trades": 0, "net_pnl": 0.0})
        for trade in self.trades:
            found[trade["sleeve"]]["closed_trades"] += 1
            found[trade["sleeve"]]["net_pnl"] += trade["net_pnl"]
        return dict(found)

    def _regimes(self, start) -> dict:
        """Per regime: the sessions it was in force (decided at the previous close) and what equity did in them."""
        found = {label: {"sessions": 0, "net_pnl": 0.0, "growth": 1.0, "defensive": 0.0} for label in REGIMES}
        previous = start
        for point in self.curve:
            if point["regime"] is not None:
                entry = found[point["regime"]]
                entry["sessions"] += 1
                entry["net_pnl"] += point["equity"] - previous
                entry["growth"] *= point["equity"] / previous if previous > 0 else 1.0
                entry["defensive"] += point["defensive_share"]
            previous = point["equity"]
        known = sum(entry["sessions"] for entry in found.values())
        return {label: {"sessions": entry["sessions"], "sessions_pct": 100 * entry["sessions"] / known if known else 0.0,
                        "net_pnl": entry["net_pnl"], "return_pct": 100 * (entry["growth"] - 1),
                        "average_defensive_pct": 100 * entry["defensive"] / entry["sessions"] if entry["sessions"] else None}
                for label, entry in found.items()}


# --------------------------------------------------------------------------- running

def _default_evaluator():
    try:
        from . import multi_sleeve
    except ImportError as error:
        raise ReplayError(f"The multi-sleeve allocator is not available in this checkout ({error}).") from None
    return multi_sleeve.evaluate_portfolio, multi_sleeve.resolve_config


def replay(data: ReplayData, scenario: Scenario = Scenario(), *, evaluator=None, config=None) -> dict:
    """One scenario over loaded data. Pure Python: no database, network or model."""
    if evaluator is None:
        evaluator, resolve = _default_evaluator()
        config = resolve(scenario.risk, scenario.overrides or None) if config is None else config
    return _Simulation(data, scenario, evaluator, config).run()


_shared: list = [None]       # the data of a worker process, sent once instead of with every scenario


def _start_worker(data):
    _shared[0] = data


def _work(job):
    scenario, evaluator, config = job
    return replay(_shared[0], scenario, evaluator=evaluator, config=config)


def run_scenarios(data: ReplayData, scenarios, *, workers: int = 1, evaluator=None, config=None) -> list[dict]:
    """Every scenario, in order. With several workers each scenario runs in its own process on a copy of the loaded data;
    an own ``evaluator`` must then be an importable function. The first error stops the run."""
    scenarios = list(scenarios)
    workers = min(max(1, int(workers)), MAX_WORKERS, len(scenarios) or 1)
    if workers == 1:
        return [replay(data, scenario, evaluator=evaluator, config=config) for scenario in scenarios]
    with ProcessPoolExecutor(max_workers=workers, initializer=_start_worker, initargs=(data,)) as pool:
        return list(pool.map(_work, [(scenario, evaluator, config) for scenario in scenarios]))


def run_guided_replay(
    data: ReplayData,
    *,
    tier: str = "moderate",
    starting_equity: float = 100_000.0,
    drift_band_pct: float = 5.0,
    rebalance_cadence: str = "quarterly",
    auto_deploy_cash: bool = True,
    cost_mode: str = "default",
    cost_multiplier: float = 1.0,
) -> dict:
    """Causal behavioral replay of Guided Investing (Prompt 93D) over cached daily bars.

    At each session close, ``guided_investing.evaluate_guided_step`` decides whether a calendar rebalance,
    drift-band rebalance, or cash deployment triggers. Approved trades fill at the next session's open with
    ``costs.fill_friction`` scaled by ``cost_multiplier``, sells before buys. Refuses to fabricate missing funds.
    """
    from . import guided_investing

    if tier not in guided_investing.GUIDED_TIERS:
        raise ValueError(f"tier must be one of {', '.join(guided_investing.GUIDED_TIERS)}.")
    if cost_mode not in COST_MODES:
        raise ValueError(f"cost_mode must be one of {', '.join(COST_MODES)}.")
    if not (math.isfinite(starting_equity) and starting_equity > 0):
        raise ValueError("starting_equity must be positive.")
    if not (math.isfinite(cost_multiplier) and cost_multiplier >= 0):
        raise ValueError("cost_multiplier must not be negative.")

    targets = guided_investing.GUIDED_TIERS[tier]["targets"]
    required = [sym for sym in guided_investing.GUIDED_SYMBOLS if targets.get(sym, 0) > 0]
    missing_req = [sym for sym in required if sym not in data.bars or not data.bars[sym]]
    if missing_req:
        raise ReplayError(
            f"Missing cached Schwab daily bars for Guided {tier} tier: {', '.join(missing_req)}."
        )

    index = {sym: {_day(bar): i for i, bar in enumerate(series)} for sym, series in data.bars.items()
             if sym in guided_investing.GUIDED_SYMBOLS}
    common_days = sorted(
        set.intersection(*(set(index[sym]) for sym in required))
    )
    run_days = [day for day in common_days if data.start <= day <= data.end]
    if len(run_days) < 2:
        raise ReplayError("The guided replay needs at least two common sessions across the tier's funds.")

    costs_by_symbol = resolve_profiles(data.bars, cost_mode)
    def friction(symbol, price):
        if cost_multiplier == 0:
            return 0.0
        profile: CostProfile = costs_by_symbol[symbol]
        px = float(price)
        half = max(profile.min_half_spread, px * profile.half_spread_bps / 10_000.0)
        slip = px * profile.slippage_bps / 10_000.0
        return (half + slip) * cost_multiplier

    holdings = dict.fromkeys(guided_investing.GUIDED_SYMBOLS, 0)
    cash = float(starting_equity)
    last_rebalanced_at = None
    pending_trades = []
    pending_trigger = None
    rebalance_counts = Counter()
    total_costs = 0.0
    total_notional = 0.0
    trades_log = []
    curve = []

    for pos, day in enumerate(run_days):
        opened, closed = session_bounds(day)
        # 1. Execute queued rebalance trades at this session's open (sells first, then buys).
        if pending_trades:
            executed_any = False
            for item in sorted(pending_trades, key=lambda t: t["side"] != "sell"):
                sym = item["symbol"]
                if sym not in index or day not in index[sym]:
                    continue
                open_px = float(data.bars[sym][index[sym][day]]["open"])
                if open_px <= 0:
                    continue
                fric = friction(sym, open_px)
                qty = int(item["quantity"])
                if item["side"] == "sell":
                    qty = min(qty, holdings[sym])
                    if qty <= 0:
                        continue
                    fill_px = max(0.0001, open_px - fric)
                    sec_fee = qty * fill_px * (_SEC_FEE / 1_000_000.0)
                    taf_fee = min(qty * _TAF, _TAF_MAX)
                    fee = sec_fee + taf_fee
                    cash += qty * fill_px - fee
                    holdings[sym] -= qty
                    total_costs += qty * fric + fee
                    total_notional += qty * open_px
                    trades_log.append({"date": day.isoformat(), "symbol": sym, "side": "sell",
                                       "quantity": qty, "price": fill_px, "trigger": pending_trigger})
                    executed_any = True
                else:
                    fill_px = open_px + fric
                    affordable = int(cash // fill_px) if fill_px > 0 else 0
                    qty = min(qty, affordable)
                    if qty <= 0:
                        continue
                    cash -= qty * fill_px
                    holdings[sym] += qty
                    total_costs += qty * fric
                    total_notional += qty * open_px
                    trades_log.append({"date": day.isoformat(), "symbol": sym, "side": "buy",
                                       "quantity": qty, "price": fill_px, "trigger": pending_trigger})
                    executed_any = True
            if executed_any and pending_trigger:
                rebalance_counts[pending_trigger] += 1
                if pending_trigger != "cash_deployment" or last_rebalanced_at is None:
                    last_rebalanced_at = opened
            pending_trades = []
            pending_trigger = None

        # 2. Mark to close.
        closes = {sym: float(data.bars[sym][index[sym][day]]["close"])
                  for sym in required if sym in index and day in index[sym]}
        equity = cash + sum(holdings[sym] * closes[sym] for sym in closes if holdings[sym])
        curve.append({"date": day.isoformat(), "equity": equity, "cash": cash})

        # 3. Evaluate at close for next open.
        if pos + 1 < len(run_days):
            step = guided_investing.evaluate_guided_step(
                closed, holdings, closes, cash,
                tier=tier, drift_band_pct=drift_band_pct,
                last_rebalanced_at=last_rebalanced_at,
                rebalance_cadence=rebalance_cadence,
                auto_deploy_cash=auto_deploy_cash,
                friction=friction,
            )
            if step["needs_action"]:
                pending_trades = step["trades"]
                pending_trigger = step["trigger"]

    equities = [p["equity"] for p in curve]
    end_eq = equities[-1]
    elapsed = (run_days[-1] - run_days[0]).days
    net_pnl = end_eq - starting_equity
    gross = net_pnl + total_costs
    avg_eq = sum(equities) / len(equities)
    ratios = daily_ratio_metrics(equities, starting_equity)
    return {
        "mode": "guided",
        "scenario": {
            "name": f"guided-{tier}" if cost_multiplier == 1.0 else f"guided-{tier}, costs x{cost_multiplier:g}",
            "tier": tier, "targets": dict(targets), "drift_band_pct": drift_band_pct,
            "rebalance_cadence": rebalance_cadence, "cost_mode": cost_mode, "cost_multiplier": cost_multiplier,
        },
        "period": {
            "start": run_days[0].isoformat(), "end": run_days[-1].isoformat(), "sessions": len(run_days),
            "symbols": sorted(required), "symbols_without_bars": list(data.missing),
            "dropped_bars": data.dropped_bars,
        },
        "metrics": {
            "starting_equity": starting_equity, "ending_equity": end_eq, "net_pnl": net_pnl,
            "return_pct": net_pnl / starting_equity * 100,
            "cagr_pct": ((end_eq / starting_equity) ** (365.25 / elapsed) - 1) * 100
            if elapsed >= MIN_CAGR_DAYS and end_eq > 0 else None,
            "total_costs": total_costs,
            "cost_drag_pct": total_costs / abs(gross) * 100 if gross else None,
            "costs_pct_of_start": total_costs / starting_equity * 100,
            "max_drawdown_pct": max_drawdown([starting_equity, *equities])[1],
            "daily_sharpe": ratios["daily_sharpe"], "daily_sortino": ratios["daily_sortino"],
            "turnover": total_notional / avg_eq if avg_eq > 0 else None,
            "total_trades": len(trades_log),
            "rebalances": sum(rebalance_counts.values()),
        },
        "rebalance_triggers": dict(rebalance_counts),
        "ending_holdings": {sym: qty for sym, qty in holdings.items() if qty},
        "ending_cash": cash,
        "trades": trades_log,
        "curve": curve,
        "limitations": list(LIMITATIONS),
        "disclaimer": DISCLAIMER,
    }
