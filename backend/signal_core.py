"""The trading decision rules PAPER and LIVE share: strategy evaluation and combination, stock sizing and exits.

Pure: plain inputs, plain results. No database, environment, clock, news, model or paper import; the callers read those
and pass them in (``now``, ``event``, ``exited_at``, ``friction``). ``paper_automation`` is the reference caller.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
import json

from . import exits, indicators, risk, signal_params
from .timeframes import INTERVAL_MINUTES, trading_bounds

MODE_STRATEGIES = {
    "sma": ("SMA crossover", "Buys an upward and sells a downward crossover of two completed-candle SMAs."),
    "ema": ("EMA crossover", "Buys and sells when the short EMA crosses the long EMA on completed candles."),
    "rsi": ("RSI (14)", "Buys a cross back above 30 and sells a cross below 70 on completed candles."),
    "macd": ("MACD histogram", "Buys and sells on MACD (12, 26, 9) histogram zero crossings."),
    "ai": ("AI-reviewed SMA crossover", "Earlier runs: an AI analyst and reviewer checked the SMA crossover and the "
                                        "account before each order."),
}
COMPONENT_LABELS = {"rsi": "RSI", "ema_cross": "EMA cross", "vwap": "VWAP", "macd": "MACD", "orb": "Opening range",
                     "adx": "ADX", "sma_cross": "SMA cross", "rsi_reversion": "RSI reversion",
                     "supertrend": "Supertrend", "ema_pullback": "EMA pullback",
                     "nr7_breakout": "NR7 breakout", "rs_leader": "RS leader"}
SIGNAL_STRATEGY_DESCRIPTIONS = {
    "rsi_reversion": (
        "RSI mean reversion (2-period + 200-SMA)",
        "Buys deep 2-period RSI pullbacks (<10) above the 200-bar SMA trend filter and sells rebounds (>90).",
    ),
    "adx": (
        "ADX directional trend",
        "Trades +DI / -DI directional crossovers only when Wilder ADX confirms an active trend (≥22).",
    ),
    "orb": (
        "Opening range breakout (ORB)",
        "Buys breakouts above and sells breakdowns below the session's first 15-bar opening range.",
    ),
    "vwap": (
        "Session VWAP crossover",
        "Buys reclaims above and sells losses below the intraday volume-weighted average price.",
    ),
    "supertrend": (
        "Supertrend ATR band",
        "Follows volatility-adaptive ATR trailing bands to ride trends while filtering whipsaw noise.",
    ),
    "ema_pullback": (
        "EMA trend pullback",
        "Enters controlled pullbacks to EMA(20) inside confirmed EMA(20)>EMA(50) uptrends on bullish reclaims.",
    ),
    "nr7_breakout": (
        "NR7 volatility breakout",
        "Enters directional expansions out of 7-bar narrow-range volatility compression coils aligned with trend.",
    ),
    "rs_leader": (
        "Relative-strength breakout",
        "Buys momentum leaders breaking above rolling N-bar highs with EMA trend confirmation.",
    ),
}
# Strategy names used by automation runs -> sweep family names used in scorecards, and back.
STRATEGY_ALIASES = {"sma": "sma_cross", "ema": "ema_cross"}
LIVE_STRATEGY_NAMES = {family: mode for mode, family in STRATEGY_ALIASES.items()}


def live_strategy_name(name: str) -> str:
    """Live automation name for a scorecard family name (sma_cross -> sma, ema_cross -> ema); other names are
    returned stripped and unchanged. strategy_key(live_strategy_name(x)) == strategy_key(x) for every family."""
    key = str(name).strip()
    return LIVE_STRATEGY_NAMES.get(key.lower().replace("-", "_").replace(" ", "_"), key)


def _combined_names():
    return [item["name"] for item in indicators.list_strategies()]


def signal_strategies():
    """Single registry signals that run as their own strategy (vwap, orb, adx). Signals that are also built-in
    modes (rsi, macd) or aliases of them (ema_cross -> ema, sma_cross -> sma) keep the mode."""
    return [name for name in indicators.list_signals() if live_strategy_name(name) not in MODE_STRATEGIES]


def runnable_strategies():
    """Every strategy name a live automation run accepts (modes, sweep aliases, single signals, combined)."""
    return [*MODE_STRATEGIES, *sorted(LIVE_STRATEGY_NAMES), *signal_strategies(), *_combined_names()]


def resolve_strategy(name):
    """Canonical strategy name: a mode key (sma, ema, rsi, macd, ai), a single registry signal (vwap, orb, adx)
    or a registered combined strategy. Sweep family names ema_cross / sma_cross resolve to the ema / sma modes
    (live_strategy_name, the inverse of the gate lookup's recommend.strategy_key)."""
    key = str(name).strip()
    low = live_strategy_name(key.lower())
    if low in ("ai", "openai"):
        return "ai"
    if low in MODE_STRATEGIES or low in signal_strategies():
        return low
    compact = key.upper().replace(" ", "")
    for registered in _combined_names():
        if registered.replace(" ", "").upper() == compact:
            return registered
    raise ValueError(f"Unknown strategy: {key[:40]}. Live automation runs: {', '.join(runnable_strategies())}.")


def is_combined(name):
    """True for strategies evaluated through indicators.evaluate_strategy (combined and single signals)."""
    return bool(name) and name not in MODE_STRATEGIES


def strategy_spec(name):
    """Argument for indicators.evaluate_strategy: a single signal becomes a one-component all-agree spec (the
    same spec backtest.resolve_strategy builds), a registered combined strategy stays a name."""
    if name in signal_strategies():
        return {"name": name, "components": [name], "agreement": "all_agree", "threshold": 1.0}
    return name


def strategy_label(name):
    if name in MODE_STRATEGIES:
        return MODE_STRATEGIES[name][0]
    if name in SIGNAL_STRATEGY_DESCRIPTIONS:
        return SIGNAL_STRATEGY_DESCRIPTIONS[name][0]
    return COMPONENT_LABELS.get(name, name)


def _family(name):
    try:
        return signal_params.family_name(name)
    except ValueError:
        return None


def validated_params(name, params):
    """(flat params or None, ok). Families with fields get default-complete validated params; combined strategies
    without a parameter family run with their registry settings (None). Invalid stored params -> ok False."""
    family = _family(name)
    if family is None or not signal_params.PARAM_FAMILIES[family]["fields"]:
        return None, not params
    try:
        return signal_params.normalize(name, params or {}), True
    except ValueError:
        return None, False


def spec_for(name, params):
    """indicators.evaluate_strategy spec: the parameter family's registry spec (what the sweep scored), else the
    registered combined strategy by name."""
    family = _family(name)
    if family is not None:
        return signal_params.to_spec(family, params or {})
    return strategy_spec(name)


def variant_key(name, params):
    """Canonical registry name and parameters, stable across reloads and JSON field order."""
    name = resolve_strategy(name)
    normalized, valid = validated_params(name, params)
    return name, json.dumps(normalized if valid else params, sort_keys=True, separators=(",", ":"))


# --- Signals ------------------------------------------------------------------

def _aware(moment, name):
    """``moment``. Raises unless it is a datetime with a timezone: a missing or naive one would be read from this
    machine's clock or in its timezone."""
    if not isinstance(moment, datetime) or moment.utcoffset() is None:
        raise ValueError(f"{name} must be a datetime with a timezone, not {moment!r}.")
    return moment


def _parsed(text, name):
    return _aware(datetime.fromisoformat(text), name)


def _minutes(interval):
    if interval not in INTERVAL_MINUTES:
        raise ValueError(f"Unknown interval {interval!r}. Use one of {', '.join(INTERVAL_MINUTES)}.")
    return INTERVAL_MINUTES[interval]


def _ordered(bars):
    """The start of each bar. Raises unless every bar starts after the one before it."""
    starts = [_parsed(bar["timestamp"], "A bar's timestamp") for bar in bars]
    if any(later <= earlier for earlier, later in zip(starts, starts[1:])):
        raise ValueError("Bars must be in time order without duplicates.")
    return starts


def _bars_to(bars, candle, *, may_lack_candle=False):
    """The bars up to and including the one that starts at the moment ``candle``, which must be there."""
    starts = _ordered(bars)
    kept = sum(start <= candle for start in starts)
    if not may_lack_candle and (not kept or starts[kept - 1] != candle):
        raise ValueError(f"The bar of the candle {candle:%Y-%m-%d %H:%M %Z} is missing.")
    return bars[:kept]


def exit_regime(bars, candle):
    """The independent exit regime for this completed candle, or unknown when it is missing."""
    if not bars or _parsed(bars[-1]["timestamp"], "A bar's timestamp") != _parsed(candle, "candle"):
        return "unknown"
    try:
        return indicators.exit_regimes(bars, latest_only=True)[-1]
    except (TypeError, ValueError):
        return "unknown"  # Malformed or missing prices cannot authorize a regime exit.


def candle_bounds(minute, interval):
    """(start, end) of the regular-session candle containing ``minute``, or None outside the session."""
    minute, length = _aware(minute, "minute"), _minutes(interval)
    session = trading_bounds(minute, "RTH")
    if session is None or not session[0] <= minute < session[1]:
        return None
    opened, closed = session
    if interval == "1d":
        return opened, closed
    duration = timedelta(minutes=length)
    start = opened + ((minute - opened) // duration) * duration
    return start, min(start + duration, closed)


def session_flatten_time(moment, lead):
    """The regular close of ``moment``'s session (early closes included) minus ``lead``, or None before that day's open
    and on a day without a session. The ``session_close`` of exit_step."""
    bounds = trading_bounds(_aware(moment, "moment"), "RTH")
    return bounds[1] - lead if bounds and moment >= bounds[0] else None


def edge_of(signal, previous):
    """Combined strategies emit a state (+1/0/-1). Orders follow only a change into +1 or -1."""
    if signal == 1 and previous != 1:
        return "up"
    if signal == -1 and previous != -1:
        return "down"
    return None


def policy_covers(policy, interval):
    """False when a scorecard of another interval stands behind the member: its entry rule and exit profile were not
    tested on the bars being traded. Members without a policy (owner-picked or untested) carry their own defaults."""
    return not policy or not interval or policy.get("interval") == interval


def variant_state_key(interval, name, serialized):
    """Canonical signal-state key scoped to both candle interval and strategy variant."""
    return json.dumps((str(interval or ""), name, serialized), separators=(",", ":"))


def auto_decision(edges, active, *, managed=(), shares=0, options=False, states=None, regimes=None, risk_level=None):
    """Pure Tier-1 combination of per-strategy edges for one ticker and candle.

    ``edges`` maps every evaluated strategy to "up", "down" or None; ``active`` lists the selected strategies with
    the primary (top-ranked) first; ``managed`` lists this run's open positions on the ticker with their entry
    strategy. Optional ``states`` ({name: -1|0|1}) and ``risk_level`` enforce correlated-group awareness and the
    level's entry criteria within hard limits. ``regimes`` is accepted for callers and not used as a gate.

    Returns {direction, fired, reason, conflict, exit, groups_fired, opposing, skip_category}. Rules:
    * a managed position never adds (no pyramiding); it exits only on its OWN entry strategy's opposite edge, even
      when that strategy is no longer selected; exit-profile positions exit through the exit engine only;
    * up and down edges among the active strategies on one candle are a conflict: no new entry and no sale of
      shares this run did not open;
    * shares this run did not open are sold only on the primary strategy's down edge;
    * flat: up edges enter (subject to the risk-level opposition and confirmation gates when states are supplied);
      down edges open a put in options mode and do nothing for shares.
    A selection change never closes anything: closing is always a strategy or exit-engine decision."""
    rp = risk.risk_profile(risk_level) if risk_level else None
    ups = [name for name in active if edges.get(name) == "up"]
    downs = [name for name in active if edges.get(name) == "down"]
    conflict = bool(ups and downs)
    out = {"direction": None, "fired": [], "conflict": conflict, "exit": False,
           "groups_fired": [], "opposing": [], "skip_category": None}
    if managed:
        primary = active[0] if active else None
        for position in managed:
            if position.get("profile") or position.get("status", "open") != "open":
                continue
            name = position.get("strategy") or primary
            want = "down" if position.get("direction", "long") == "long" else "up"
            if name and position.get("entry_edge", edges.get(name)) == want:
                return dict(out, direction=want, fired=[name], exit=True, position=position,
                            groups_fired=[indicators.strategy_group(name)],
                            reason=f"{strategy_label(name)} signalled {want}: the exit rule of the strategy that opened "
                                   "the position.")
        if all(position.get("profile") for position in managed):
            return dict(out, skip_category="managed_holding",
                        reason="Holding a position the exit engine manages under its exit profile. No new entry "
                               "while holding.")
        names = sorted({strategy_label(p.get("strategy") or primary or "") for p in managed if not p.get("profile")})
        return dict(out, skip_category="managed_holding",
                    reason=f"Holding a position opened by {', '.join(n for n in names if n) or 'this run'}; no "
                           "exit signal from it. No new entry while holding.")
    if conflict:
        return dict(out, skip_category="signal_conflict",
                    reason="Conflicting signals: " + ", ".join(strategy_label(n) for n in ups) + " up; "
                           + ", ".join(strategy_label(n) for n in downs) + " down. No new entry.")
    if shares and downs:
        return dict(out, skip_category="unmanaged_holding",
                    reason="This run has no assigned shares to sell on the downward signal.")

    def check_entry(direction, fired):
        groups = list(dict.fromkeys(indicators.strategy_group(n) for n in fired))
        want_state = 1 if direction == "up" else -1
        opposing = []
        if isinstance(states, dict) and rp is not None and rp.require_no_opposition:
            fired_groups = set(groups)
            # Mean-reversion pullbacks intentionally enter while a slower trend strategy may still be cooling;
            # otherwise block entries when an active strategy in a distinct style group holds the opposite state.
            pure_reversion = all(indicators.strategy_group(n) == "mean_reversion" for n in fired)
            opposing = [
                n for n in active
                if n not in fired and states.get(n) == -want_state
                and (not pure_reversion or indicators.strategy_group(n) == "mean_reversion")
                and (indicators.strategy_group(n) not in fired_groups or rp.level == "conservative")
            ]
            if opposing:
                return dict(out, groups_fired=groups, opposing=opposing, skip_category="opposing_active_state",
                            reason=f"Skipped ({rp.level} risk): {', '.join(strategy_label(n) for n in fired)} signalled "
                                   f"{direction}, but active {', '.join(strategy_label(n) for n in opposing)} remains "
                                   f"{'bearish' if want_state > 0 else 'bullish'}.")
        if rp is not None and rp.require_multi_confirm and len(active) >= 2:
            active_groups = {indicators.strategy_group(n) for n in active}
            primary = active[0]
            if len(active_groups) >= 2 and primary not in fired and len(groups) < 2:
                return dict(out, groups_fired=groups, skip_category="insufficient_confirmation",
                            reason=f"Skipped ({rp.level} risk): secondary {', '.join(strategy_label(n) for n in fired)} "
                                   f"signalled {direction} without primary ({strategy_label(primary)}) or multi-group "
                                   "confirmation.")
        group_note = (f" ({len(groups)} style group{'s' if len(groups) != 1 else ''}: {', '.join(groups)})"
                      if len(fired) > 1 else "")
        return dict(out, direction=direction, fired=fired, groups_fired=groups,
                    reason=", ".join(strategy_label(n) for n in fired) + f" signalled {direction}{group_note}.")

    if ups:
        return check_entry("up", ups)
    if downs and options:
        return check_entry("down", downs)
    if downs:
        return dict(out, skip_category="short_disabled_shares",
                    reason=", ".join(strategy_label(n) for n in downs) + " signalled down while flat. No order.")
    if not active:
        return dict(out, skip_category="watch_only",
                    reason="Watch-only: no strategy is active for this ticker until the owner confirms one.")
    return dict(out, skip_category="no_signal",
                reason="No entry or exit signal from " + ", ".join(strategy_label(n) for n in active) + ".")


@dataclass(frozen=True)
class Evaluation:
    decision: dict          # auto_decision's result plus "label"
    record: dict            # the state to store and pass back as ``previous`` (automation_signals.signal_json)
    signals: dict           # {strategy: crossover, signal, ready, regime, params, label}
    from_state: frozenset   # strategies whose "up" is a standing state (entry_rule "state"), not a crossover
    cooling: bool           # inside the re-entry cooldown after ``exited_at``


def evaluate_strategies(*, bars, candle, interval, active, positions=(), previous=None, shares=0, options=False,
                        mixed=False, risk_level=None, exited_at=None, reviewed=False, reseed=False, first_is_edge=False,
                        may_lack_candle=False):
    """Evaluate every active strategy (plus the entry strategy of each open position) on the bars completed by
    ``candle`` and combine the edges (auto_decision).

    ``active`` are the selection's members (strategy, params, entry_rule, policy), the primary first; ``positions`` the
    run's own open lots (id, strategy, params, status, direction, profile); ``previous`` the last record or None.

    Strategies selected from a scorecard use the entry rule it was validated with (``entry_rule`` "state"): while the
    ticker is flat, a bullish completed bar enters even without a fresh crossover, as backtest.simulate_bars does. It
    needs a state seeded on an earlier bar of this interval, never fires on a re-seeding candle, and waits out the
    re-entry cooldown after ``exited_at``. ``reviewed`` runs pay for an AI review per offer, so a standing state is
    offered once per session and strategy (a new crossover or a held position resets that). Bearish entries (puts)
    still need a fresh down transition.

    ``reseed`` (or a record marked "reseed") only records the states, for a resume, downtime or any gap in the candles.
    So does a call without ``previous``, unless ``first_is_edge`` says that a strategy already in a state is a fresh edge
    then (PAPER). ``bars`` must be in time order and hold the bar of ``candle``; ``may_lack_candle`` (PAPER) evaluates
    the earlier bars when it has no price."""
    interval, prior = str(interval or ""), previous or {}
    if interval:        # a PAPER snapshot may not name one
        _minutes(interval)
    started = _parsed(candle, "candle")
    bars = _bars_to(bars, started, may_lack_candle=may_lack_candle)
    active_variants = {m["strategy"]: variant_key(m["strategy"], m.get("params")) for m in active}
    position_variants = {p["id"]: variant_key(p["strategy"], p.get("params")) for p in positions if p.get("strategy")}
    prior_states, prior_interval = prior.get("variant_states") or {}, prior.get("interval")
    interval_switched = bool(interval and prior_interval and str(prior_interval) != interval)
    # Resume, downtime-continue (Prompt 79 E2), or timeframe switch: every state re-seeds from current completed
    # bars on this candle, so neither a missed paused edge nor a cross-timeframe state mismatch can fabricate an order.
    reseed = bool(reseed or prior.get("reseed") or (previous is None and not first_is_edge))
    seeding = reseed or interval_switched
    flat = not positions and not shares
    state_rule = {m["strategy"] for m in active if m.get("entry_rule") == "state"
                  and policy_covers(m.get("policy"), interval)} if flat else set()
    cooling = False
    if exited_at is not None and flat:
        bounds = candle_bounds(started, interval or "1m")
        if bounds is None:
            raise ValueError(f"The candle {candle} is outside the regular session.")
        cooling = not risk.reentry_ready(exited_at, started, bounds[1])
    session = risk.to_eastern(started).date().isoformat()
    offered = {} if positions else dict(prior.get("offered") or {})
    from_state = set()
    states, regimes, edges, signals, votes = {}, {}, {}, {}, []
    variant_states, variant_regimes, variant_edges = {}, {}, {}
    for name, serialized in dict.fromkeys((*active_variants.values(), *position_variants.values())):
        params = json.loads(serialized)
        variant = variant_state_key(interval, name, serialized)
        try:
            result = indicators.evaluate_strategy(spec_for(name, params), bars)
            state, ready, regime = int(result["signal"]), bool(result["ready"]), result.get("regime", "unknown")
            reasons = list(result.get("reasons") or [])[:3]
        except Exception as error:      # one broken strategy never blocks the others
            state, ready, regime, reasons = 0, False, "unknown", [f"Evaluation failed ({type(error).__name__})."]
        edge = None     # re-seeding, or a newly selected strategy: seeded now, needs a fresh transition
        if ready and not seeding:
            if previous is None:
                edge = edge_of(state, None)
            elif variant in prior_states:
                edge = edge_of(state, prior_states[variant])
                if (edge is None and state == 1 and name in state_rule and active_variants[name] == (name, serialized)
                        and not (reviewed and offered.get(variant) == session)):
                    edge = "up"
                    from_state.add(name)
        if edge == "up" and cooling:        # no offer and no paid review
            edge = None
        if edge == "up":
            offered[variant] = session
        variant_states[variant], variant_regimes[variant], variant_edges[(name, serialized)] = state, regime, edge
        if name in active_variants and active_variants[name] != (name, serialized):
            continue
        states[name], regimes[name], edges[name] = state, regime, edge
        signals[name] = {"crossover": edge, "signal": state, "ready": ready, "regime": regime,
                         "params": params, "label": strategy_label(name)}
        votes.append({"name": name, "signal": state, "ready": ready, "regime": regime, "edge": edge,
                      "reason": "; ".join(str(r) for r in reasons)[:200]})
    managed = [dict(p, entry_edge=variant_edges[position_variants[p["id"]]]) if p["id"] in position_variants else p
               for p in positions]
    names = [m["strategy"] for m in active]
    decision = auto_decision(edges, names, managed=managed, shares=shares if not options or mixed else 0,
                             options=options, states=states, regimes=regimes, risk_level=risk_level)
    if reseed:
        decision["reason"] = ("Re-seeded after the pause: strategy states were recorded from current completed bars. "
                              "Missed signals are not replayed; the next fresh transition can trade.")
    elif interval_switched:
        decision["reason"] = (
            f"Re-seeded after timeframe switch ({prior_interval} -> {interval}): strategy states were recorded from "
            f"current completed {interval} bars; the next fresh transition can trade."
        )
    elif cooling and not decision["direction"]:
        decision["reason"] = f"{decision['reason']} Re-entry waits after the exit at " \
                             f"{risk.to_eastern(exited_at):%H:%M} ET."
    fired, crossover = decision["fired"], decision["direction"]
    decision["label"] = " + ".join(strategy_label(n) for n in fired) if fired else "Selected strategies"
    value = 1 if crossover == "up" else -1 if crossover == "down" else 0
    record = {"strategy": "auto", "signal": value, "score": float(value), "interval": interval,
              "regime": regimes.get(fired[0]) if fired else next(iter(regimes.values()), "unknown"),
              "exit_regime": exit_regime(bars, candle) if interval else "unknown",
              "ready": any(v["ready"] for v in votes), "votes": votes, "reasons": [decision["reason"]],
              "candle": candle, "crossover": crossover, "states": states, "regimes": regimes,
              "variant_states": variant_states, "variant_regimes": variant_regimes,
              "offered": {key: day for key, day in offered.items() if key in variant_states},
              "reseeded": seeding, "active": names, "conflict": decision["conflict"]}
    return Evaluation(decision, record, signals, frozenset(from_state), cooling)


def entry_signal(record, strategy, params, *, entry_candle, interval=None):
    """(signal_flipped, regime_ok) for exit_step: what the entry strategy says now, from the last stored record.
    Only a candle after ``entry_candle`` counts, on the interval the lot was opened on, and never a re-seeding one."""
    if not entry_candle:
        raise ValueError("The entry candle is missing.")
    record = record or {}
    candle = record.get("candle")
    after_entry = bool(candle and not record.get("reseeded") and (
        entry_candle == "0" or _parsed(candle, "candle") > _parsed(entry_candle, "entry candle")))
    traded = str(record.get("interval") or "")
    after_entry = after_entry and (not interval or not traded or str(interval) == traded)
    if strategy and "variant_states" in record:
        name, serialized = variant_key(strategy, params)
        variant = variant_state_key(traded, name, serialized)
        legacy = json.dumps((name, serialized), separators=(",", ":"))

        def stored(field):
            values = record.get(field) or {}
            found = values.get(variant)
            return values.get(legacy) if found is None and not traded else found

        state = stored("variant_states")
    elif strategy and isinstance(record.get("states"), dict):
        # Auto-selected runs: the position's own entry strategy decides a signal reversal, not the active set.
        state = record["states"].get(strategy)
    else:
        state = record.get("signal")
    regime = record.get("exit_regime") if after_entry else None
    return after_entry and state == -1, exits.regime_ok(regime)


def exit_signal_time(record, interval):
    candle = (record or {}).get("candle")
    if candle and interval in INTERVAL_MINUTES and (bounds := candle_bounds(_parsed(candle, "candle"), interval)):
        return bounds[1]
    return None


# --- Sizing -------------------------------------------------------------------

# Stock rules a caller may leave out of ``settings``. The risk percent and the position cap have no default.
SIZING_DEFAULTS = {"atr_period": 14, "stock_stop_atr_mult": 1.5, "stock_trail_atr_mult": 1.0, "stock_stop_pct": 0.01,
                   "stock_slippage": 0.01}


@dataclass(frozen=True)
class Sizing:
    quantity: int
    stop_distance: float
    trail: float | None
    atr: float | None
    dollars_at_risk: Decimal
    notional: Decimal
    reason: str | None      # why the quantity is 0
    stop_basis: str         # "atr", or "pct" when no usable ATR stop exists yet
    detail: dict            # every input and cap, safe to show and store


def stock_sizing(*, bars, candle, close, equity, cash, held_notional=0, settings, profile=None, level=None, friction=0,
                 max_risk_pct=0.05):
    """Size of a long stock entry at ``close`` (the candle's close, or the limit price of the order).

    Stop: ATR multiple (percent fallback). Quantity: risk.size_entry from equity, risk percent, stop distance and
    slippage, capped by cash and max_position_pct of equity. Never a fixed share count. ``held_notional`` is the dollars
    already held in the ticker, ``friction`` the dollars per share a fill gives up. ``risk_pct`` and
    ``max_position_pct`` are fractions of equity. With an exit profile the stop and trail come from its ATR multiples:
    the same distance sizes the entry and places the stop, so dollars at risk match the stop that is managed."""
    o = {**SIZING_DEFAULTS, **settings}
    for name, high in (("risk_pct", max_risk_pct), ("max_position_pct", 1)):
        if not 0 < o[name] <= high:
            raise ValueError(f"{name} is a fraction of equity above 0 and at most {high}, not {o[name]}.")
    close = float(close)
    bars = _bars_to(bars, _parsed(candle, "candle"))
    atr = risk.average_true_range([c["high"] for c in bars], [c["low"] for c in bars], [c["close"] for c in bars],
                                  int(o["atr_period"]))
    if profile:
        profile = exits.risk_adjusted_profile(profile, level)
    stop_mult = profile.stop_atr if profile else o["stock_stop_atr_mult"]
    trail_mult = (profile.trail_atr if profile else o["stock_trail_atr_mult"]) or None
    distance, basis = risk.atr_stop_distance(atr, stop_mult), "atr"
    if not distance or distance >= close:
        distance, basis = close * o["stock_stop_pct"], "pct"
    trail = risk.atr_stop_distance(atr, trail_mult) if atr and trail_mult else None
    detail = risk.size_entry(equity, o["risk_pct"], round(distance, 6), price=close + friction, cash=cash,
                             slippage=o["stock_slippage"], multiplier=risk.STOCK_MULTIPLIER,
                             max_position_pct=o["max_position_pct"], held_notional=held_notional)
    detail.update(instrument="stock", stop_basis=basis, atr=None if atr is None else round(atr, 6),
                  stop_distance=round(distance, 6), max_loss=detail["dollars_at_risk"], risk_level=level,
                  held_notional=str(held_notional))
    return Sizing(detail["quantity"], distance, trail, atr, Decimal(detail["dollars_at_risk"]),
                  Decimal(detail["notional"]), detail["reason"], basis, detail)


# --- Exits --------------------------------------------------------------------

@dataclass(frozen=True)
class ExitStep:
    decision: risk.ExitDecision | None      # action "exit" or "reduce", None to hold
    reduce: tuple | None                    # (shares to sell, scale-out levels they cover)
    state: exits.ExitState                  # the state to store
    last_bar: str | None                    # the last bar consumed; pass it back and read bars after it
    scale_out_partial: int = 0
    signal_exit_at: datetime | None = None


def holds_overnight(profile):
    return profile.horizon == "swing" or profile.flatten == "none"


def minute_profile(profile, interval, *, overnight=False):
    """The stored profile as exit_step applies it to one-minute bars: max hold in bars of the traded ``interval``
    becomes minutes, and a profile that would hold overnight flattens at the session close unless a swing one is allowed
    to. To show it only: exit_step adapts the stored profile itself, and a second time would multiply max hold again."""
    profile = exits.ExitProfile.from_dict(profile)
    minutes, changes = _minutes(interval), {}
    if profile.max_hold_bars is not None and minutes > 1:
        changes["max_hold_bars"] = profile.max_hold_bars * minutes
    if holds_overnight(profile) and (profile.horizon != "swing" or not overnight):
        changes["flatten"] = "session_close"
    return replace(profile, **changes) if changes else profile


def rebase_state(state, fill):
    """Shift a provisional ExitState to the actual stock fill (ATR distances are kept)."""
    state = exits.ExitState.from_dict(state)
    delta = float(fill) - state.entry_price
    if abs(delta) < 1e-9:
        return state
    shift = lambda v: None if v is None else round(v + delta, 10)
    return replace(state, entry_price=float(fill), stop=max(0.01, shift(state.stop)), target=shift(state.target),
                   high_water=float(fill))


def requantify(state, quantity):
    """The state of a new lot at the quantity that filled."""
    return replace(exits.ExitState.from_dict(state), quantity=float(quantity), remaining_quantity=float(quantity))


def _first_exit(actions):
    """(exit action or None, [reduce actions]) from one exits.evaluate result."""
    exit_action = next((a for a in actions if a.kind == "exit"), None)
    return exit_action, ([] if exit_action else [a for a in actions if a.kind == "reduce"])


def exit_step(*, state, profile, interval, overnight=False, bars, trade, now, opened, last_bar, session_close,
              event="none", signal_flipped=False, regime_ok=None, signal_at=None, atr=None, cost_allowance=0.0,
              scale_out_partial=0):
    """What a managed long stock lot does now: new completed one-minute bars first, then the latest fresh trade. Stops,
    break-even, trail and scale-out prices are absolute, so 1m bars resolve the run-interval rule more finely.

    ``state`` (ExitState or its dict) carries the shares still held in ``remaining_quantity``. ``profile`` is the one
    stored at the entry, for bars of ``interval``; it is adapted here (minute_profile), and only a swing lot with
    ``overnight`` stays past the close. ``bars`` are (candle, late) pairs that start after ``last_bar`` and ended by
    ``now``, oldest first (bar_reads.new_bars); ``late`` marks a bar of late-delivered prints. ``trade`` ({"price"}) is
    None unless the print is fresh, inside the regular session and after the entry. ``session_close`` is the flatten time of ``now``'s session, or a function that gives it for any moment
    (None before the open); a lot opened on an earlier day flattens at once unless its profile holds overnight.
    ``event`` is exits.event_state's word, ``signal_flipped`` and ``regime_ok`` come from entry_signal.
    ``scale_out_partial`` are shares already sold of a scale-out level that has not filled completely."""
    _aware(now, "now")
    _aware(opened, "opened")
    starts = _ordered([candle for candle, _ in bars])
    if starts and (last_bar and starts[0] <= _parsed(last_bar, "last_bar") or starts[-1] + timedelta(minutes=1) > now):
        raise ValueError("Bars must start after last_bar and have ended by now.")
    state, profile = exits.ExitState.from_dict(state), minute_profile(profile, interval, overnight=overnight)
    flatten_at = session_close if callable(session_close) else lambda _: session_close
    def context(at, *, flat_at):
        available = signal_at is None or signal_at <= at
        return dict(atr=atr, signal_flipped=available and signal_flipped, regime_ok=regime_ok if available else None,
                    event=event, cost_allowance_per_unit=cost_allowance, now=at, session_close=flat_at)

    def result(decision=None, reduce=None):
        return ExitStep(decision, reduce, state, last_bar, scale_out_partial)

    def leave(reason, price=None):
        step = result(risk.ExitDecision("exit", reason, price, state.high_water, state.stop))
        return replace(step, signal_exit_at=signal_at) if reason in ("regime_exit", "signal_reversal") else step

    def decide(action, reduces):
        """The step for an exit or reduce, or None when the levels were already sold."""
        nonlocal state, scale_out_partial
        if action is not None:
            return leave(action.reason, action.price)
        quantity = min(max(0, sum(int(a.quantity) for a in reduces) - scale_out_partial), int(state.remaining_quantity))
        if quantity == 0:
            state = replace(state, scaled_levels_done=state.scaled_levels_done + len(reduces))
            scale_out_partial = 0
            return None
        return result(risk.ExitDecision("reduce", "scale_out", reduces[0].price, state.high_water, state.stop),
                      (quantity, len(reduces)))

    # Between bars, and in the part-minute after the entry, nothing counts toward max hold.
    tick_profile = replace(profile, max_hold_bars=None)
    # An entry exactly on the minute holds that whole bar, as the backtest counts it (H2 parity); any later fill
    # holds only part of it.
    entry_minute = opened.replace(second=0, microsecond=0) if opened.second or opened.microsecond else None
    for start, (candle, late) in zip(starts, bars):
        partial_minute, last_bar = start == entry_minute, candle["timestamp"]
        if late:
            # A bar holding a late-delivered print is consumed without acting on its prices (no stop move, no
            # price exit); it still counts toward max hold.
            state = replace(state, bars_held=state.bars_held + (not partial_minute))
            continue
        end = start + timedelta(minutes=1)
        ctx = context(end, flat_at=flatten_at(end - timedelta(seconds=1)))
        actions = exits.evaluate(tick_profile if partial_minute else profile, state, candle, ctx)
        action, reduces = _first_exit(actions)
        held = state.bars_held
        # Stop moves apply for the next bar; quantities change only when the routed SELL fills.
        state = exits.apply_actions(profile, state, candle, [a for a in actions if a.kind == "move_stop"])
        if partial_minute:
            state = replace(state, bars_held=held)
        if action is None and reduces and not sum(a.quantity for a in reduces):
            # Levels too small to sell a whole share are booked without an order.
            state = replace(state, scaled_levels_done=state.scaled_levels_done + len(reduces))
        elif action is not None or reduces:
            step = decide(action, reduces)
            if step:
                return step
    # Between bars: the latest fresh trade can trigger stops, targets, scale-outs and state exits, and the session
    # flatten fires on time alone. Ticks never move stops or count toward max hold.
    carried = risk.to_eastern(opened).date() < risk.to_eastern(now).date()
    ctx = context(now, flat_at=now if carried else flatten_at(now))
    if trade is not None:
        action, reduces = _first_exit(exits.evaluate(tick_profile, state, {"close": float(trade["price"])}, ctx))
        if action is not None or sum(a.quantity for a in reduces):
            return decide(action, reduces) or result()
        return result()
    # No fresh trade: stale prices never trigger price exits, but time and event flattens still apply (the
    # mandatory 15:30 ET zero-DTE flatten first, as in exits._close_reason).
    if profile.flatten == "zero_dte" and now >= exits.zero_dte_flatten_time(now):
        return leave("zero_dte_flatten")
    if profile.flatten != "none" and ctx["session_close"] is not None and now >= ctx["session_close"]:
        return leave("session_flatten")
    if event == "flatten" and profile.event_exit == "flatten":
        return leave("event_flatten")
    if signal_at is not None and (reason := exits.signal_exit_reason(profile, exits.ExitContext.of(ctx))):
        return leave(reason)
    return result()
