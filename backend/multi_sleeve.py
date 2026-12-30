"""Daily portfolio allocation and close-of-bar exit decisions for paper and replay."""

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from math import floor, sqrt
from statistics import mean, stdev

from . import costs, exits, risk, ticker_ranking, universe
from .timeframes import EASTERN, session_bounds

SESSIONS_PER_YEAR = 252
MOMENTUM_WINDOWS = ((63, .25), (126, .35), (252, .40))
MOMENTUM_SKIP = 5
MIN_DEFENSIVE_BARS = 5
STOCK_SLEEVES = ("momentum", "mean_reversion", "breakout_continuation")
VARIANT_VERSION = "multi-sleeve-101.1"
VARIANTS = ("control", "A", "B", "C", "D")
CORE = "spy_core"
COOLDOWN_SESSIONS = 3
UNAVAILABLE_EVENT = {
    "blocked": False, "status": "calendar_unavailable", "reason": "Event calendar unavailable.",
    "event_kind": None, "event_date": None, "trading_days_away": None,
}


@dataclass(frozen=True)
class MultiSleeveConfig:
    risk_level: str = "balanced"
    target_vol: float | None = None
    max_open_stop_risk: float | None = None
    momentum_budget: float = .65
    reversion_budget: float = .35
    breakout_sleeve_enabled: bool = False
    breakout_budget: float = .0
    trim_preset: str | None = None
    max_positions: int | None = None
    max_position_pct: float = .20
    min_hold_hours: int = 24
    blackout_trading_days: int = 2
    options_sleeve_enabled: bool = False
    ai_target_advisor_enabled: bool = False
    defensive_etfs: tuple[str, ...] = ("SGOV", "SHY")
    momentum_stop_atr: float = 2.75
    reversion_stop_atr: float = 2.5


def _bounded(raw, default, low, high):
    value = risk._num(raw)
    return default if value is None else min(high, max(low, value))


def resolve_config(risk_level: str = "balanced", overrides: dict | None = None) -> MultiSleeveConfig:
    raw = overrides or {}
    profile = risk.risk_profile(risk_level)
    level = profile.level
    defaults = dict(target_vol=risk.MULTI_SLEEVE_TARGET_VOL[level],
                    max_open_stop_risk=risk.MULTI_SLEEVE_STOP_RISK[level])
    thresholds = {}
    for name, (default, low, high, kind) in risk.MULTI_SLEEVE_BOUNDS.items():
        value = _bounded(raw.get(name), defaults.get(name, default), low, high)
        thresholds[name] = int(round(value)) if kind == "int" else value
    momentum = _bounded(raw.get("momentum_budget"), .65, 0, 1)
    reversion = _bounded(raw.get("reversion_budget"), .35, 0, 1)
    breakout_on = raw.get("breakout_sleeve_enabled") is True
    breakout = _bounded(raw.get("breakout_budget"), .20 if breakout_on else .0, 0, 1) if breakout_on else .0
    gross = max(1, momentum + reversion + breakout)
    raw_trim = raw.get("trim_preset")
    trim_preset = str(raw_trim).strip().lower() if isinstance(raw_trim, str) and raw_trim.strip().lower() in exits.TRIM_PRESETS else None
    funds = raw.get("defensive_etfs")
    defensive = tuple(dict.fromkeys(s for s in funds if isinstance(s, str) and s in risk.STOP_RISK_EXEMPT)) if (
        isinstance(funds, (list, tuple))
    ) else ("SGOV", "SHY")
    return MultiSleeveConfig(
        risk_level=level, momentum_budget=momentum / gross, reversion_budget=reversion / gross,
        breakout_sleeve_enabled=breakout_on, breakout_budget=breakout / gross, trim_preset=trim_preset,
        max_positions=int(_bounded(raw.get("max_positions"), profile.max_positions_cap, 1, profile.max_positions_cap)),
        max_position_pct=_bounded(raw.get("max_position_pct"), profile.max_position_pct_cap,
                                  .01, profile.max_position_pct_cap),
        blackout_trading_days=int(_bounded(raw.get("blackout_trading_days"), 2, 2, 10)),
        options_sleeve_enabled=(raw.get("options_sleeve_enabled") is True or raw.get("multi_day_options_sleeve") is True),
        ai_target_advisor_enabled=raw.get("ai_target_advisor_enabled") is True,
        defensive_etfs=defensive, **thresholds,
    )


def read_event_status(symbol, as_of, *, db_path=None, window_trading_days=2, event_status_fn=None):
    """Resolve events before invoking the allocator. Calendar access belongs to the caller's I/O path."""
    if universe.is_etf(symbol):
        return dict(UNAVAILABLE_EVENT, status="etf_exempt", reason=None)
    if event_status_fn is None:
        try:
            from .event_calendar import blackout_status
        except ModuleNotFoundError as error:
            if error.name != f"{__package__}.event_calendar":
                raise
            return dict(UNAVAILABLE_EVENT)
        event_status_fn = blackout_status
    return event_status_fn(symbol, as_of, db_path=db_path, window_trading_days=window_trading_days) or dict(
        UNAVAILABLE_EVENT
    )


def _moment(value):
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000 if abs(value) >= 10**11 else value, UTC)
        except (OSError, OverflowError, ValueError):
            return None
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return result.astimezone(UTC) if result.tzinfo is not None else result.replace(tzinfo=UTC)


class ReplayWindow(list):
    """A single window of immutable Lab bars. Keep normalization local to one replay."""
    def __init__(self, bars, cache):
        super().__init__(bars)
        self.cache = cache


def _history(bars, cutoff):
    if isinstance(bars, ReplayWindow):
        # Cache individual observations only. Recheck cutoff on every window,
        # and preserve the standard last-observation and ordering rules.
        daily = {}
        for raw in bars:
            key = id(raw)
            pair = bars.cache.get(key)
            if pair is None or pair[0] is not raw:
                parsed = _history([raw], cutoff)
                if not parsed:
                    continue
                pair = bars.cache[key] = (raw, parsed[0])
            bar = pair[1]
            if bar["timestamp"] <= cutoff:
                daily[bar["timestamp"]] = bar
        return list(map(daily.get, sorted(daily)))[-(SESSIONS_PER_YEAR + MOMENTUM_SKIP + 1):]
    daily = {}
    for bar in bars:
        at = _moment(bar.get("timestamp", bar.get("ts_ms", bar.get("time"))))
        if at is None or at > cutoff:
            continue
        close = risk._num(bar.get("close"))
        if close is None or close <= 0:
            continue
        opened, high, low = (risk._num(bar.get(key)) for key in ("open", "high", "low"))
        opened = opened if opened is not None and opened > 0 else close
        high = max(high or close, opened, close)
        low = min(low if low is not None and low > 0 else close, opened, close)
        daily[at] = dict(timestamp=at, open=opened, high=high, low=low, close=close)
    return list(map(daily.get, sorted(daily)))[-(SESSIONS_PER_YEAR + MOMENTUM_SKIP + 1):]


def _vol(closes, sessions):
    if len(closes) <= sessions:
        return None
    values = closes[-sessions - 1:]
    return stdev(b / a - 1 for a, b in zip(values, values[1:])) * sqrt(SESSIONS_PER_YEAR)


def _above(closes, sessions):
    return closes[-1] > mean(closes[-sessions:]) if len(closes) >= sessions else None


def _macro(closes):
    spy = closes.get("SPY", [])
    short, long = _vol(spy, 20), _vol(spy, 60)
    above_200, above_50 = _above(spy, 200), _above(spy, 50)
    breadth_checks = [
        above for symbol, prices in closes.items() if symbol not in universe.DEFENSIVE_ETFS
        for span in (50, 200) if (above := _above(prices, span)) is not None
    ]
    breadth = mean(breadth_checks) if breadth_checks else None
    if short is None:
        scalar = 0.0
    else:
        vol_scale = min(1.0, .20 / max(short, .01), max(.12, 1.25 * (long or 0)) / max(short, .01))
        scalar = vol_scale * (.50 if above_200 is False else 1) * (.75 if above_50 is False else 1)
        scalar *= .40 + .60 * breadth if breadth is not None else .65
    return dict(label="risk_on" if scalar >= .70 else "cautious" if scalar >= .35 else "risk_off",
                scalar=scalar, spy_vol_20d=short, spy_vol_60d=long, spy_above_200d=above_200, breadth=breadth)


def _momentum(closes):
    prior = closes[:-MOMENTUM_SKIP]
    weights = [(period, weight) for period, weight in MOMENTUM_WINDOWS if len(prior) >= period]
    if not weights:
        return None
    total = sum(weight for _, weight in weights)
    spans = [(min(period, len(prior) - 1), weight) for period, weight in weights]
    return sum(weight * (prior[-1] / prior[-span - 1] - 1) /
               max(.05, _vol(prior, span) or 0) for span, weight in spans) / total


def _trend(closes):
    return _above(closes, 200) if len(closes) >= 200 else _above(closes, 150)


def _residual(stock, sector, spy):
    def prices(bars):
        return {bar["timestamp"].date(): bar["close"] for bar in bars}

    own, peer, market = prices(stock), prices(sector), prices(spy)
    days = sorted(own.keys() & peer.keys() & market.keys())[-66:]
    if len(days) < 26 or days[-1] != stock[-1]["timestamp"].date():
        return None
    returns = []
    for start, end in zip(days, days[5:]):
        own_return = own[end] / own[start] - 1
        returns.append((own_return - (peer[end] / peer[start] - 1),
                        own_return - (market[end] / market[start] - 1)))
    vs_sector, vs_spy = returns[-1]
    benchmark = [item[0] for item in returns[:-5]]
    z = (vs_sector - mean(benchmark)) / max(stdev(benchmark), .0025)
    return z, vs_sector, vs_spy


def _ema(values, period=5):
    average = mean(values[:period])
    for value in values[period:]:
        average += 2 / (period + 1) * (value - average)
    return average


def _atr(bars):
    return risk.average_true_range([b["high"] for b in bars], [b["low"] for b in bars], [b["close"] for b in bars])


def sleeve_profile(sleeve, config):
    profile = exits.default_profile("multi_sleeve")
    if sleeve == CORE:
        # A regime allocation uses its own rebalance, never a stock profit ladder.
        return replace(profile, stop_atr=config.momentum_stop_atr, scale_out=(), target_atr=None,
                       signal_reversal=False, regime_exit=False)
    if sleeve == "mean_reversion":
        base = replace(profile, stop_atr=config.reversion_stop_atr, target_atr=min(2.5, 2 * config.reversion_stop_atr),
                       trail_atr=1.5, breakeven_after_r=1.0, scale_out=((1.25, 0.45),))
    elif sleeve == "breakout_continuation":
        base = replace(profile, stop_atr=min(2.5, config.momentum_stop_atr), target_atr=None,
                       trail_atr=2.5, breakeven_after_r=1.25, scale_out=((1.5, 0.30), (3.0, 0.35)))
    else:
        base = replace(profile, stop_atr=config.momentum_stop_atr)
    return exits.apply_trim_preset(base, config.trim_preset) if config.trim_preset else base


def _exit(symbol, sleeve, reason, price, *, override=False, quantity=None):
    return dict(symbol=symbol, sleeve=sleeve, reason=reason, override_min_hold=override,
                quantity=quantity, price=price, note=reason.replace("_", " ").capitalize() + ".")


def _position_exit(symbol, held, history, closes, residuals, momentum_set, events, adverse, now, config):
    sleeve = held.get("sleeve") or "momentum"
    bars = history.get(symbol, [])
    bar = bars[-1] if bars else None
    close = bar["close"] if bar else None
    if sleeve == "defensive":
        return None
    if symbol in adverse:
        return _exit(symbol, sleeve, "adverse_news", close, override=True)
    if not universe.is_etf(symbol) and events.get(symbol, {}).get("trading_days_away") == 0:
        return _exit(symbol, sleeve, "event_flatten", close, override=True)
    if bar is None:
        return None
    opened = _moment(held.get("opened_at"))
    quantity = int(held["quantity"])
    stop, initial = risk._num(held.get("stop_price")), risk._num(held.get("initial_risk"))
    entry = risk._num(held["entry_price"])
    if opened is not None and bar["timestamp"] < opened:
        return None
    if stop is not None:
        initial_stop = entry - initial if entry is not None and initial else stop
        # A ratcheted stop is the as-of stop, so it might have moved after this bar's low.
        # The live and replay bar engines test the pre-bar stop before applying stop moves.
        if bar["low"] <= initial_stop or close <= stop:
            raised = stop > initial_stop + 1e-9 or entry is not None and stop > entry
            reason = "trailing_stop" if sleeve in ("momentum", CORE) and raised else "hard_stop"
            price = min(initial_stop, bar["open"]) if bar["low"] <= initial_stop else close
            return _exit(symbol, sleeve, reason, price, override=True)
    if entry and initial and sleeve == "momentum" and not held.get("scaled_out"):
        scale_price = entry + 2.5 * initial
        if quantity >= 4 and bar["high"] >= scale_price:
            return _exit(symbol, sleeve, "scale_out", scale_price, override=True, quantity=floor(.33 * quantity))
    if sleeve == "mean_reversion":
        atr_at_entry = initial / config.reversion_stop_atr if initial else None
        target = entry + min(2 * initial, 2.5 * atr_at_entry) if entry and initial else None
        if target and bar["high"] >= target:
            return _exit(symbol, sleeve, "mean_reversion_target", target, override=True)
        residual = residuals.get(symbol)
        if (len(bars) >= 5 and close >= _ema(closes[symbol])) or (residual and residual[0] >= 0):
            return _exit(symbol, sleeve, "mean_reversion_target", close, override=True)
    hold = held.get("min_hold_until") or (opened + timedelta(hours=config.min_hold_hours) if opened else None)
    if sleeve == "momentum" and len(bars) >= 68 and symbol not in momentum_set and exits.signal_exit_allowed(now, hold):
        return _exit(symbol, sleeve, "momentum_rank_exit", close)
    return None


def entry_risk_pct(variant, config, peak_equity):
    """The caller advances the peak after a completed close. Never size on that peak."""
    cap = risk.RISK_PCT[config.risk_level]
    if variant not in ("C", "D"):
        return cap
    peak = max(25_000., risk._num(peak_equity) or 0.)
    return min(cap, .005 + .01 * (25_000. / peak))


def round_trip_cost(symbol, price, *, one_way=0.):
    """Frozen default spread plus slip both ways and sell fees per share (uncapped TAF)."""
    profile = costs.default_profile(symbol)
    side = max(profile.min_half_spread, price * profile.half_spread_bps / 10_000)
    side += price * profile.slippage_bps / 10_000
    return 2 * max(side, one_way) + price * 27.8 / 1_000_000 + .000166


def _returns(bars):
    window = bars[-ticker_ranking.CLUSTER_LOOKBACK_DAYS - 1:]
    return {_moment(b.get("timestamp", b.get("ts_ms"))).date(): b["close"] / a["close"] - 1
            for a, b in zip(window, window[1:])}


def _core_weight(variant, config, regime):
    weight = {"risk_on": .20, "cautious": .10, "risk_off": 0.}[regime]
    # D alone tests a different *core* cap. All single names retain the profile cap.
    return round(3 * weight, 2) if variant == "D" else min(config.max_position_pct, weight)


def entry_capacity(symbol, sleeve, price, distance, *, variant, config, equity, cash,
                   peak_equity, history, positions, macro, working_buy_risk=0., one_way=0.,
                   history_only=False):
    """Maximum incremental shares and refusal reason, at proposal or actual fill.

    Positions include prior accepted proposals and their marks. A core add shares
    the existing stop (or tightens it), and reserves single-name risk cumulatively.
    """
    if variant not in VARIANTS or (variant == "D" and history_only is not True):
        raise ValueError("Unknown variant or historical-only variant D outside the Lab.")
    existing = positions.get(symbol, {})
    if existing and (sleeve not in (CORE, "defensive") or existing.get("sleeve") != sleeve):
        return 0, "already_held"
    if not existing and len(positions) >= config.max_positions:
        return 0, "slot_limit"
    if equity <= 0 or price <= 0 or cash < price:
        return 0, "insufficient_cash"
    current = existing.get("quantity", 0)
    cap = config.max_position_pct
    if sleeve == CORE:
        if symbol != "SPY" or variant not in ("B", "C", "D"):
            return 0, "invalid_core"
        cap = _core_weight(variant, config, macro["label"])
    elif sleeve == "defensive":
        if symbol not in risk.STOP_RISK_EXEMPT:
            return 0, "invalid_defensive"
        cap = min(cap, max(0., 1 - macro["scalar"]))
    room = min(floor(cash / price), floor(equity * cap / price) - current)
    if room <= 0:
        return 0, "position_limit"
    if sleeve == "defensive":
        return room, None
    if not distance or distance <= 0 or distance >= price or (existing and not existing.get("stop_price")):
        return 0, "invalid_stop"
    if existing:
        distance = min(distance, price - existing["stop_price"])
    friction = round_trip_cost(symbol, price, one_way=one_way)
    if distance <= 0 or (variant != "control" and friction > .10 * distance):
        return 0, "friction"
    # Budget both existing and requested exposure against current marks. No
    # credit for a planned sale or for a tighter stop until either takes effect.
    others = set(positions) - {symbol} - risk.STOP_RISK_EXEMPT
    if len(others) >= 2:
        returns = {s: _returns(history.get(s, [])) for s in others | {symbol}}
        if ticker_ranking.cluster_refusal(symbol, others, returns, max_per_cluster=2):
            return 0, "cluster_limit"
    total_risk = working_buy_risk
    own_risk = vol_used = 0.
    for name, held in positions.items():
        if name in risk.STOP_RISK_EXEMPT:
            continue
        mark = held.get("mark") or (history[name][-1]["close"] if history.get(name) else held["entry_price"])
        amount = risk.open_stop_risk(name, held["quantity"], mark, held.get("stop_price"),
                                     multiplier=held.get("multiplier", 1))
        if name == symbol:
            own_risk = amount
        total_risk += amount
        vol = _vol([b["close"] for b in history.get(name, [])], 60)
        if vol is None:
            return 0, "insufficient_history"
        vol_used += held["quantity"] * mark * max(.05, vol)
    vol = _vol([b["close"] for b in history.get(symbol, [])], 60)
    if vol is None:
        return 0, "insufficient_history"
    vol_room = equity * config.target_vol * macro["scalar"] - vol_used
    room = min(room, floor(vol_room / (price * max(.05, vol))))
    if room <= 0:
        return 0, "volatility_limit"
    remaining = min(equity * config.max_open_stop_risk - total_risk,
                    equity * entry_risk_pct(variant, config, peak_equity) - own_risk)
    room = min(room, max(0, floor(remaining / (distance + friction))))
    return (room, None) if room else (0, "stop_risk_limit")


def _fresh_trigger(sleeve, bars, prices, atr, prior_residual=None):
    """Require a new price event on the last closed candle, including on cold start."""
    if not atr or len(bars) < 22:
        return False
    if sleeve == "mean_reversion":
        # The first recovery after relative weakness, never a falling knife.
        return bool(prior_residual and prior_residual[0] <= -1 and
                    prices[-3] >= prices[-2] < prices[-1] <= prices[-2] + 2 * atr)
    above = prices[-1] > max(b["high"] for b in bars[-21:-1])
    was_above = prices[-2] > max(b["high"] for b in bars[-22:-2])
    reclaim = prices[-2] <= mean(prices[-21:-1]) and prices[-1] > mean(prices[-20:])
    return ((above and not was_above or sleeve == "momentum" and reclaim)
            and 0 < prices[-1] - prices[-2] <= 2 * atr
            and prices[-1] <= mean(prices[-20:]) + 2 * atr)


def _entry_clock(state, held, day):
    """One tick per session, even if the caller retries. Exits restart the cooldown."""
    if state.get("day") != day:
        state["day"] = day
        state["tick"] = state.get("tick", 0) + 1
    last = state.setdefault("last", {})
    for symbol in set(state.get("held", [])) - held.keys():
        last[symbol] = state["tick"]
    state["held"] = sorted(held)
    return last


def _rebalance(state, as_of, regime):
    day = as_of.astimezone(EASTERN).date()
    first = not any(session_bounds(day - timedelta(days=n)) for n in range(1, day.weekday() + 1))
    due = state.get("regime") != regime or first and state.get("rebalance") != str(day)
    state["regime"] = regime
    if due:
        state["rebalance"] = str(day)
    return due


def evaluate_portfolio(
    as_of: datetime,
    bars_by_symbol: dict[str, list[dict]],
    *,
    equity: float,
    cash: float,
    open_positions: dict[str, dict] | None = None,
    working_buy_risk: float = 0.0,
    config: MultiSleeveConfig | None = None,
    event_statuses: dict[str, dict] | None = None,
    adverse_news: dict[str, dict] | None = None,
    variant: str = "control",
    peak_equity: float | None = None,
    history_only: bool = False,
    entry_state: dict | None = None,
    entry_symbols=None,
) -> dict:
    """Supply completed bars and persist entry_state between sessions for research.

    peak_equity is the highest prior completed net close, seeded with initial
    equity. Entries are deltas, defensive_allocation is a total share target.
    """
    return _allocate(as_of, bars_by_symbol, equity=equity, cash=cash, open_positions=open_positions,
                     working_buy_risk=working_buy_risk, config=config, event_statuses=event_statuses,
                     adverse_news=adverse_news, variant=variant, peak_equity=peak_equity, history_only=history_only,
                     entry_state=entry_state, entry_symbols=entry_symbols)


def _allocate(as_of, bars_by_symbol, *, equity, cash, open_positions, working_buy_risk, config, event_statuses,
              adverse_news, entry_symbols=None, variant="control", peak_equity=None, history_only=False, entry_state=None):
    if variant not in VARIANTS or (variant == "D" and history_only is not True):
        raise ValueError("Unknown variant or historical-only variant D outside the Lab.")
    research = variant != "control"
    core = variant in ("B", "C", "D")
    if as_of.tzinfo is None:
        raise ValueError("as_of must include a timezone.")
    as_of = as_of.astimezone(UTC)
    config = resolve_config(config.risk_level, asdict(config)) if config else resolve_config()
    held, events, adverse = open_positions or {}, event_statuses or {}, adverse_news or {}
    history = {symbol: series for symbol, bars in bars_by_symbol.items() if (series := _history(bars, as_of))}
    closes = {symbol: [b["close"] for b in bars] for symbol, bars in history.items()}
    macro = _macro(closes)
    equity, cash = max(0, risk._num(equity) or 0), max(0, risk._num(cash) or 0)
    risk_used = max(0, risk._num(working_buy_risk) or 0) + sum(
        risk.open_stop_risk(symbol, position["quantity"], closes.get(symbol, [position["entry_price"]])[-1],
                            position.get("stop_price"), multiplier=position.get("multiplier", 1))
        for symbol, position in held.items()
    )
    cap = config.max_open_stop_risk
    risk_fraction = risk_used / equity if equity else 0.0
    headroom = equity * max(0, cap - risk_fraction)
    out = dict(as_of=as_of.isoformat(), config=asdict(config), macro_regime=macro,
               open_stop_risk_pct=min(1.0, risk_fraction), stop_risk_cap_pct=cap,
               remaining_risk_budget_pct=headroom / equity if equity else 0.0,
               exits=[], entries=[], defensive_allocation=None, skipped=[])
    candidates = {s: {} for s in STOCK_SLEEVES}
    residuals = {}
    previous_residuals = {}
    configured = sorted(set(history) if entry_symbols is None else set(history) & set(entry_symbols))
    instruments = sorted(set(configured) | set(held))
    for symbol in instruments:
        if symbol not in history or symbol in risk.STOP_RISK_EXEMPT or (core and symbol == "SPY"):
            continue
        bars, prices = history[symbol], closes[symbol]
        if not universe.is_etf(symbol):
            sector = universe.SECTOR_BY_SYMBOL.get(symbol, "SPY")
            residual = _residual(bars, history.get(sector, []), history.get("SPY", []))
            if residual is not None:
                residuals[symbol] = residual
                if research and residual[0] < 0:
                    previous_residuals[symbol] = _residual(bars[:-1], history.get(sector, [])[:-1],
                                                          history.get("SPY", [])[:-1])
        score = _momentum(prices)
        if score is not None and score > 0 and _trend(prices) is not False:
            candidates["momentum"][symbol] = score
        residual = residuals.get(symbol)
        if residual and (residual[0] <= -1.0 or research and residual[0] < 0) and (
            residual[1] < 0 and residual[2] < 0 and _trend(prices) and
            prices[-1] < _ema(prices)
        ):
            candidates["mean_reversion"][symbol] = -residual[0]
        if config.breakout_sleeve_enabled and len(bars) >= 55 and _trend(prices):
            prior_20_high = max(b["high"] for b in bars[-21:-1])
            if prices[-1] > prior_20_high:
                vol_60 = max(_vol(prices, 60) or 0.15, 0.05)
                candidates["breakout_continuation"][symbol] = (prices[-1] / prior_20_high - 1.0) / vol_60

    def ranked(sleeve):
        return sorted(candidates[sleeve], key=lambda sym: (-candidates[sleeve][sym], sym))

    momentum_slots = max(1, round(config.max_positions * config.momentum_budget))
    breakout_slots = max(1, round(config.max_positions * config.breakout_budget)) if config.breakout_sleeve_enabled else 0
    reversion_slots = max(1, config.max_positions - momentum_slots - breakout_slots)
    momentum_set = set(ranked("momentum")[:momentum_slots + 1])
    for symbol, position in sorted(held.items()):
        decision = _position_exit(symbol, position, history, closes, residuals, momentum_set, events, adverse,
                                  as_of, config)
        if decision:
            out["exits"].append(decision)

    available_slots = max(0, config.max_positions - len(held))
    if research:
        state = entry_state if entry_state is not None else {}
        day = as_of.astimezone(EASTERN).date().isoformat()
        last = _entry_clock(state, held, day)
        observed = state.setdefault("observed", {})
        reserved = dict(held)
        peak = risk._num(peak_equity) or equity
        out.update(variant=variant, version=VARIANT_VERSION, entry_risk_pct=entry_risk_pct(variant, config, peak))
        leaving = {item["symbol"] for item in out["exits"]}
        for symbol in leaving:
            last[symbol] = state["tick"]

        def propose(symbol, sleeve, atr, status, score, weight):
            nonlocal available_slots, cash
            price = closes[symbol][-1]
            profile = sleeve_profile(sleeve, config)
            distance = min(price - .01, profile.stop_atr * atr)
            old = reserved.get(symbol, {})
            if old.get("stop_price"):
                distance = min(distance, price - old["stop_price"])
            room, refusal = entry_capacity(
                symbol, sleeve, price, distance, variant=variant, config=config, equity=equity, cash=cash,
                peak_equity=peak, history=history, positions=reserved, macro=macro,
                working_buy_risk=max(0., risk._num(working_buy_risk) or 0.), history_only=history_only)
            quantity = min(room, floor(max(0., weight) * equity / price))
            if not quantity:
                out["skipped"].append(dict(symbol=symbol, sleeve=sleeve, reason=refusal or "allocation_limit",
                                           event_status=status))
                return 0.
            fraction = price * quantity / equity
            stop = price - distance
            thesis = dict(sleeve=sleeve, signal_score=score, atr=atr, realized_vol_60d=_vol(closes[symbol], 60),
                          regime=macro["label"], event_status=status, sector=universe.SECTOR_BY_SYMBOL.get(symbol, "SPY"),
                          round_trip_per_share=round_trip_cost(symbol, price), variant=variant, version=VARIANT_VERSION)
            out["entries"].append(dict(
                symbol=symbol, sleeve=sleeve, target_weight=fraction, quantity=quantity, entry_price=price,
                stop_price=stop, stop_distance=distance, stop_risk_pct=quantity * distance / equity,
                exit_profile=profile.to_dict(), min_hold_until=(as_of + timedelta(hours=config.min_hold_hours)).isoformat(),
                thesis=thesis, event_status=status, score=score))
            reserved[symbol] = dict(sleeve=sleeve, quantity=old.get("quantity", 0) + quantity,
                                    entry_price=price, mark=price, stop_price=stop)
            available_slots -= int(not old)
            cash = max(0., cash - quantity * price)
            last[symbol] = state["tick"]
            return fraction

        if core and _rebalance(state, as_of, macro["label"]) and "SPY" in history and "SPY" not in leaving:
            target = _core_weight(variant, config, macro["label"])
            price = closes["SPY"][-1]
            old = held.get("SPY", {})
            delta = floor(equity * target / price) - old.get("quantity", 0)
            if delta < 0 and old.get("sleeve") == CORE:
                out["exits"].append(_exit("SPY", CORE, "core_rebalance", price, override=True, quantity=-delta))
            elif delta > 0 and "SPY" in configured and "SPY" not in adverse and (
                old or state["tick"] - last.get("SPY", -100) > COOLDOWN_SESSIONS
            ):
                if atr := _atr(history["SPY"]):
                    propose("SPY", CORE, atr, "etf_exempt", target, target)

    sleeve_schedule = [("mean_reversion", config.reversion_budget, reversion_slots)]
    if config.breakout_sleeve_enabled and config.breakout_budget > 0:
        sleeve_schedule.append(("breakout_continuation", config.breakout_budget, breakout_slots))
    sleeve_schedule.append(("momentum", config.momentum_budget, momentum_slots))
    for sleeve, budget, slots in sleeve_schedule:
        available = []
        for symbol in ranked(sleeve):
            if symbol in held or symbol not in configured or any(e["symbol"] == symbol for e in out["entries"]):
                continue
            event = events.get(symbol, UNAVAILABLE_EVENT)
            status = "etf_exempt" if universe.is_etf(symbol) else event.get("status") or "calendar_unavailable"
            reject = ("adverse_news" if symbol in adverse else status if event.get("blocked")
                      and status != "etf_exempt" else None)
            atr, vol = _atr(history[symbol]), _vol(closes[symbol], 60)
            if not reject and (not atr or vol is None):
                reject = "insufficient_history"
            if research and atr:
                key = f"{sleeve}/{symbol}"
                candle = history[symbol][-1]["timestamp"].isoformat()
                fresh = _fresh_trigger(sleeve, history[symbol], closes[symbol], atr, previous_residuals.get(symbol))
                if state["tick"] - last.get(symbol, -100) <= COOLDOWN_SESSIONS:
                    reject = reject or "cooldown"
                elif not fresh or candle <= observed.get(key, ""):
                    reject = reject or "stale_signal"
                if fresh:
                    # A refused, skipped or partially filled setup also expires.
                    observed[key] = max(observed.get(key, ""), candle)
            if reject:
                out["skipped"].append(dict(symbol=symbol, sleeve=sleeve, reason=reject, event_status=status))
            else:
                available.append((symbol, status, atr, max(vol, .05)))
        if research:
            slots = max(0, slots - sum(p.get("sleeve") == sleeve for p in held.values()))
        else:
            available = available[:slots]
        # The sum of weight × asset volatility is a conservative portfolio-vol bound
        # (perfect positive correlation). Inverse volatility shares this bound across slots.
        volatility_budget = budget * macro["scalar"] * config.target_vol
        sleeve_weight = budget * macro["scalar"]
        sleeve_weight -= sum(
            p["quantity"] * closes.get(s, [p["entry_price"]])[-1] / equity for s, p in held.items()
            if equity and p.get("sleeve") == sleeve
        )
        profile = sleeve_profile(sleeve, config)
        diversification = max(1, min(slots, len(available)))
        for symbol, status, atr, vol in available:
            if research:
                if not slots:
                    break
                weight = min(sleeve_weight, volatility_budget / (diversification * vol))
                used = propose(symbol, sleeve, atr, status, candidates[sleeve][symbol], weight)
                sleeve_weight -= used
                slots -= int(used > 0)
                continue
            price = closes[symbol][-1]
            distance = min(price - .01, atr * profile.stop_atr)
            stop = price - distance
            weight = min(config.max_position_pct, sleeve_weight, volatility_budget / (diversification * vol))
            sizing = risk.size_entry(equity, min(risk.RISK_PCT[config.risk_level], headroom / equity) if equity else 0,
                                     distance, price=price, cash=cash, max_position_pct=max(0, weight))
            quantity = sizing["quantity"] if weight > 0 and available_slots else 0
            if not quantity:
                out["skipped"].append(dict(symbol=symbol, sleeve=sleeve, reason="allocation_limit", event_status=status))
                continue
            risk_dollars = risk.open_stop_risk(symbol, quantity, price, stop)
            actual_weight = quantity * price / equity
            score = candidates[sleeve][symbol]
            thesis = dict(sleeve=sleeve, signal_score=score, atr=atr, realized_vol_60d=vol, regime=macro["label"],
                          event_status=status, sector=universe.SECTOR_BY_SYMBOL.get(symbol, "SPY"))
            out["entries"].append(dict(
                symbol=symbol, sleeve=sleeve, target_weight=actual_weight, quantity=quantity, entry_price=price,
                stop_price=stop, stop_distance=distance, stop_risk_pct=risk_dollars / equity,
                exit_profile=profile.to_dict(), min_hold_until=(as_of + timedelta(hours=config.min_hold_hours)).isoformat(),
                thesis=thesis, event_status=status, score=score,
            ))
            available_slots -= 1
            headroom = max(0, headroom - risk_dollars)
            cash = max(0, cash - quantity * price)
            sleeve_weight -= actual_weight
    _allocate_defensive(out, history, held, cash, equity, config, available_slots)
    return out


def _allocate_defensive(out, history, held, cash, equity, config, available_slots):
    funds = [(s, len(history.get(s, ()))) for s in config.defensive_etfs]
    symbol = next((s for s, count in funds if count >= MIN_DEFENSIVE_BARS), None)
    if symbol is None:
        symbol = next((s for s, count in funds if count > 0), None)
    if not symbol or not equity:
        return
    for name, position in held.items():
        if position.get("sleeve") == "defensive" and name != symbol:
            out["exits"].append(_exit(name, "defensive", "defensive_rebalance", None, override=True))
    current = int(held.get(symbol, {}).get("quantity") or 0)
    price = history[symbol][-1]["close"]
    desired_weight = min(config.max_position_pct, 1 - out["macro_regime"]["scalar"])
    quantity = max(0, min(floor(equity * desired_weight / price), current + floor(cash / price)))
    if not (available_slots or current):
        quantity = 0
    out["defensive_allocation"] = dict(symbol=symbol, target_weight=quantity * price / equity,
                                       quantity=quantity, entry_price=price)
