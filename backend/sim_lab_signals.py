"""Closed-candle candidate selection for historical Lab runs only."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import exits, legacy_intraday, risk, signal_core, universe
from .horizons import INTERVAL_MINUTES
from .timeframes import EASTERN, session_bounds


def cluster(symbol):
    if symbol in universe.PRECIOUS_METALS_SYMBOLS:
        return "precious_metals"
    if symbol in universe.SECTOR_ETFS:
        return symbol
    return universe.SECTOR_BY_SYMBOL.get(symbol, universe.category_for(symbol))


def strength_of(result, hist=()):
    """Prefer the registry's aligned confidence, including a real zero."""
    for key in ("confidence", "strength"):
        value = risk._num(result.get(key))
        if value is not None:
            return min(1., max(0., value))
    votes = result.get("votes") or {}
    aligned = []
    for vote in votes.values() if isinstance(votes, dict) else votes:
        if vote.get("signal") != result.get("signal") or vote.get("ready") is False:
            continue
        value = risk._num(vote.get("confidence", vote.get("strength")))
        weight = risk._num(vote.get("weight", 1))
        if value is not None and weight and weight > 0:
            aligned.append((value, weight))
    if aligned:
        return min(1., max(0., sum(v * w for v, w in aligned) / sum(w for _, w in aligned)))
    if result.get("score") is not None:
        return min(1., abs(risk._num(result["score"]) or 0.))
    # A direction alone conveys no magnitude. In the absence of indicator
    # evidence, scale the completed move by prior candle ranges only.
    if len(hist) >= 2:
        prior = hist[-15:-1]
        width = sum(b["high"] - b["low"] for b in prior) / len(prior)
        if width > 0:
            return min(1., abs(hist[-1]["close"] - hist[-2]["close"]) / width)
    return 0.


def _gap_pullback(hist, interval):
    """Distinguish a pullback from a straight gap continuation, using only observed prices."""
    last = datetime.fromisoformat(hist[-1]["timestamp"]).astimezone(EASTERN)
    bounds = session_bounds(last.date())
    if not bounds:
        return False
    today = []
    for bar in reversed(hist):
        at = datetime.fromisoformat(bar["timestamp"])
        if at < bounds[0]:
            break
        today.append(bar)
    if len(today) < 2 or len(today) == len(hist):
        return False
    opening = today[-1]
    prior = hist[-len(today) - 1]
    previous = session_bounds(legacy_intraday._previous_trading_day(last.date()))
    prior_open = datetime.fromisoformat(prior["timestamp"])
    if not previous or not prior_open < previous[1] <= prior_open + timedelta(minutes=INTERVAL_MINUTES[interval]):
        return False
    if datetime.fromisoformat(opening["timestamp"]) != bounds[0] or prior["close"] <= 0:
        return False
    gap = opening["open"] / prior["close"] - 1
    # The ensemble verifies the previous close, EMA stack, time and VWAP support.
    # Require a dip below the preceding close and a bullish recovery as well.
    return (.004 - 1e-10 <= gap <= .05 + 1e-10 and today[0]["low"] < today[1]["close"]
            and today[0]["close"] > max(today[0]["open"], today[1]["close"]))


@dataclass
class SignalSelector:
    engine: str
    config: dict
    horizon: str
    interval: str
    prior: dict = field(default_factory=dict)
    cooldown: dict = field(default_factory=dict)
    _evaluated: dict = field(default_factory=dict)

    def __post_init__(self):
        self.fresh = self.config.get("fresh_entries") is True
        self.intraday = self.engine == "legacy_intraday"
        self.auto = self.engine == "auto_select"
        self.specs = {}
        if self.intraday:
            return
        names = (self.config.get("auto_strategies") or ["ema", "rsi_reversion", "macd", "adx", "vwap"]
                 if self.auto else [self.config.get("strategy") or "ema"])
        for name in names:
            resolved = signal_core.resolve_strategy(name)
            # The historical AI mode reviews deterministic SMA candidates.
            base = "sma" if resolved == "ai" else resolved
            self.specs[resolved] = signal_core.spec_for(base, {} if self.auto else self.config.get("strategy_params") or {})

    def exited(self, symbol, at):
        minutes = (legacy_intraday.resolve_config(self.config.get("intraday_config")).reentry_cooldown_minutes
                   if self.intraday else 0)
        bars = self.config.get("cooldown_bars", 3 if self.fresh else 0)
        if bars or minutes:
            self.cooldown[symbol] = (bars, at + timedelta(minutes=minutes))

    def _indicator(self, name, hist):
        # A held Auto strategy and the fresh-entry tracker observe the same
        # immutable last candle. Only cache that single result per strategy.
        cached = self._evaluated.get(name)
        if cached is not None and cached[0] is hist[-1]:
            return cached[1]
        result = signal_core.indicators.evaluate_strategy(self.specs[name], hist)
        self._evaluated[name] = (hist[-1], result)
        return result

    def exit_inputs(self, lot, hist):
        """Reevaluate the actual entry strategy, even after Auto's ranking changes."""
        profile = lot["profile"]
        inputs = {}
        if profile.signal_reversal:
            name = lot["playbook"].removesuffix("_continuation")
            result = self._indicator(name, hist)
            inputs["signal_flipped"] = result.get("ready", True) and result.get("signal") == -lot["direction"]
        if profile.regime_exit:
            inputs["regime_ok"] = exits.regime_ok(signal_core.exit_regime(hist, hist[-1]["timestamp"]))
        return inputs

    def _evaluate(self, hist):
        if self.intraday:
            result = legacy_intraday.evaluate_ensemble(
                hist, hist[-1]["timestamp"], self.config.get("intraday_config"),
                horizon=self.horizon, interval=self.interval)
            name = result.get("primary_strategy")
            if name and result.get("signal", 0) > 0:
                marginal = name == "gap_and_go" and not _gap_pullback(hist, self.interval)
                yield name, result, marginal
            return
        for name in self.specs:
            result = self._indicator(name, hist)
            direction = result.get("signal", 0)
            if not direction or result.get("ready") is False or (direction < 0 and self.engine != "options_sim"):
                continue
            # In the registry a real EMA reclaim has strength >= .70. The .55
            # continuation and .35 held stance are not fresh pullback setups.
            vote = (result.get("votes") or {}).get("ema_pullback", {})
            marginal = name == "ema_pullback" and strength_of(vote or result) < .70
            yield name, result, marginal

    def select(self, symbol, hist, now, skips):
        """Observe every bar, even while held or cooling down, so stale states cannot rearm."""
        if self.fresh and symbol not in self.prior:
            self.prior[symbol] = {(name, ev["signal"]) for name, ev, marginal in self._evaluate(hist[:-1])
                                  if not marginal} if len(hist) > 1 else set()
        previous = self.prior.get(symbol, set())
        current = set()
        candidates = []
        for name, result, marginal in self._evaluate(hist):
            direction = result["signal"]
            score = strength_of(result, hist)
            if marginal:
                if self.fresh:
                    skips[f"{name}_continuation"] += 1
                    continue
                name += "_continuation"
            key = (name, direction)
            current.add(key)
            if self.fresh and key in previous:
                skips["not_rearmed"] += 1
                continue
            candidates.append((score, name, result))
        self.prior[symbol] = current
        if symbol in self.cooldown:
            bars, earliest = self.cooldown[symbol]
            if bars > 0 or now <= earliest:
                self.cooldown[symbol] = (max(0, bars - 1), earliest)
                if candidates:
                    skips["cooldown"] += 1
                return None
            del self.cooldown[symbol]
        if not candidates:
            return None
        # Exact ties use a stable canonical name, never the submitted order.
        score, name, result = min(candidates, key=lambda c: (-c[0], c[1]))
        prof = (exits.ExitProfile.from_dict(result["exit_profile"]) if result.get("exit_profile")
                else exits.paper_default_profile(self.horizon))
        regime = result.get("regime") or "unknown"
        if regime == "unknown" and len(hist) > 20:
            recent = hist[-21:-1]
            displacement = hist[-1]["close"] - recent[0]["close"]
            width = sum(b["high"] - b["low"] for b in recent) / len(recent)
            regime = "range" if abs(displacement) <= width else "trend_up" if displacement > 0 else "trend_down"
        return dict(playbook=name, direction=result["signal"], strength=score, profile=prof,
                    regime=regime,
                    risk_pct=float(result.get("risk_pct") or self.config.get("risk_pct", .02)),
                    max_position_pct=float(result.get("max_position_pct") or self.config.get("max_position_pct", .25)))
