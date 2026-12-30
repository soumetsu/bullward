"""Cash and entry-lot accounting for the Lab. No broker or database access."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import math

from . import exits, risk
from .sim_lab_signals import cluster


def sell_fees(qty, price):
    return qty * price * 27.80 / 1_000_000 + min(qty * .000166, 8.30)


def stock_friction(profile, price, multiplier):
    half = max(profile.min_half_spread, price * profile.half_spread_bps / 10_000)
    return half * multiplier, price * profile.slippage_bps / 10_000 * multiplier


def trial_risk(config, peak, requested, variant):
    limit = min(requested, risk.RISK_PCT[config.risk_level])
    if variant in ("C", "D"):
        limit = min(limit, .005 + .01 * min(1., 25_000 / peak))
    return limit


@dataclass
class LabBook:
    cash: float
    profiles: dict
    cost_mult: float
    lots: dict = field(default_factory=dict)
    marks: dict = field(default_factory=dict)
    receivables: dict = field(default_factory=lambda: defaultdict(float))
    costs: Counter = field(default_factory=Counter)
    skips: Counter = field(default_factory=Counter)
    trades: list = field(default_factory=list)
    notional: float = 0.
    distributions: float = 0.

    def units(self, symbol):
        return sum(p["state"].remaining_quantity for p in self.lots.get(symbol, ()))

    def actions(self, events, day, pending_entries, pending_exits, errors):
        """Ex-date rights belong to yesterday's lots, even if sold at this open."""
        for sym, action in events.items():
            factor = float(action.get("split", 1.))
            cash = float(action.get("cash", 0.))
            if not math.isfinite(factor) or factor <= 0 or not math.isfinite(cash) or cash < 0:
                raise ValueError("Invalid corporate action.")
            pay = action.get("pay_date")
            if factor != 1:
                if sym in self.marks:
                    self.marks[sym] /= factor
                for orders in (pending_entries, pending_exits):
                    order = orders.get(sym)
                    if order:
                        if order.get("quantity") is not None:
                            order["quantity"] *= factor
                        for key in ("atr", "stop_distance", "limit_price"):
                            if order.get(key) is not None:
                                order[key] /= factor
            for lot in self.lots.get(sym, ()):
                if lot["instrument"] != "stock":
                    if factor != 1:
                        errors.add("Modeled option contract adjustments are unavailable.")
                    continue
                state = lot["state"]
                if factor != 1:
                    lot["state"] = state = replace(
                        state, quantity=state.quantity * factor,
                        remaining_quantity=state.remaining_quantity * factor,
                        entry_price=state.entry_price / factor, stop=state.stop / factor,
                        high_water=state.high_water / factor,
                        initial_risk_per_unit=state.initial_risk_per_unit / factor,
                        target=state.target / factor if state.target is not None else None)
                    for key in ("low_water", "atr", "entry_spread", "entry_slip", "dividend"):
                        lot[key] /= factor
                if cash:
                    amount = state.remaining_quantity * cash
                    self.distributions += amount
                    lot["dividend"] += cash
                    if not pay:
                        errors.add(f"{sym} dividend pay date missing. Receivable excluded from cash.")
                    self.receivables[pay] += amount
        for pay in list(self.receivables):
            if pay and pay <= day:
                self.cash += self.receivables.pop(pay)

    def value(self, mark):
        return sum(lot["state"].remaining_quantity * lot["multiplier"] * mark(lot)
                   for lots in self.lots.values() for lot in lots)

    def equity(self, mark):
        return self.cash + sum(self.receivables.values()) + self.value(mark)

    def stop_risk(self, mark):
        return sum(risk.open_stop_risk(symbol, lot["state"].remaining_quantity, mark(lot),
                                       lot["state"].stop, multiplier=lot["multiplier"])
                   for symbol, lots in self.lots.items() for lot in lots)

    def allocator_positions(self):
        out = {}
        for sym, lots in self.lots.items():
            qty = self.units(sym)
            def weighted(key):
                return sum(getattr(p["state"], key) * p["state"].remaining_quantity for p in lots) / qty
            out[sym] = dict(quantity=qty, shares=qty, entry_price=weighted("entry_price"),
                            stop_price=weighted("stop"), initial_risk=weighted("initial_risk_per_unit"),
                            atr=lots[-1]["atr"], opened_at=lots[0]["entry_time"], sleeve=lots[0]["playbook"],
                            scaled_out=any(p["state"].scaled_levels_done for p in lots))
        return out

    def _charge(self, qty, reference, spread, slip, fee=0.):
        self.notional += reference * qty
        self.costs["spread"] += spread * qty
        self.costs["slippage"] += slip * qty
        self.costs["fees"] += fee

    def buy(self, order, opened, reference, spread, slip, mark, *, max_stop_risk, friction_gate, option=None):
        """Reprice and resize at the actual open, with earlier fills already debited."""
        sym = order["symbol"]
        profile = order["profile"]
        mult = 100 if option else 1
        fill = reference + spread + slip
        distance = order.get("stop_distance") or risk.atr_stop_distance(order["atr"], profile.stop_atr)
        if order["playbook"] == "spy_core" and sym in self.lots:
            # An addition shares the stop of the position, so it never risks more than the distance to it.
            distance = min(distance, fill - max(lot["state"].stop for lot in self.lots[sym]))
        defense = order["playbook"] == "defensive"
        if not (0 < distance < fill):
            self.skips["invalid_stop"] += 1
            return
        if order.get("limit_price") is not None and fill > order["limit_price"]:
            self.skips["limit_price"] += 1
            return
        round_trip = 2 * (spread + slip) + (0 if option else sell_fees(1, reference))
        if friction_gate and not defense and round_trip > .1 * distance:
            self.skips["friction_over_0.1R"] += 1
            return
        equity = self.equity(mark)
        held = self.units(sym) * reference
        caps = {"cash": self.cash / (fill * mult),
                "position_limit": (equity * order["max_position_pct"] - held) / (fill * mult)}
        if not defense:
            unit_risk = (distance + spread + slip) * mult
            budget = equity * order["risk_pct"]
            if sym in self.lots:
                budget -= sum(risk.open_stop_risk(sym, p["state"].remaining_quantity, mark(p), p["state"].stop)
                              for p in self.lots[sym])
            caps["risk_limit"] = budget / unit_risk
            caps["aggregate_risk"] = (max_stop_risk * equity - self.stop_risk(mark)) / unit_risk
        if order.get("quantity") is not None:
            caps["quantity"] = order["quantity"]
        if order.get("target_weight") is not None:
            # Core weights may describe an additional purchase. The position cap
            # always applies to the resulting whole position, including prior lots.
            target = equity * order["target_weight"]
            if not order.get("incremental"):
                target -= held
            # The allocator reports weights at the market mark. Using the
            # ask here systematically drops a share, even for a one-share
            # top-up. Cash and the hard position cap still use the full fill.
            caps["target_weight"] = target / (reference * mult)
        reason = min(caps, key=caps.get)
        qty = math.floor(caps[reason] + 1e-10)
        if qty <= 0:
            self.skips[reason] += 1
            return
        atr = distance / profile.stop_atr
        state = exits.open_state(profile, "long", fill, qty, atr)
        self.cash -= qty * fill * mult
        self._charge(qty * mult, reference, spread, slip)
        self.lots.setdefault(sym, []).append(dict(
            entry_id=f"{sym}:{opened}", symbol=sym, instrument="stock", playbook=order["playbook"],
            regime=order.get("regime", "unknown"), strength=order["strength"], entry_time=opened,
            direction=order["direction"],
            multiplier=mult, profile=profile, state=state, atr=atr, low_water=fill, dividend=0.,
            entry_spread=spread, entry_slip=slip, ai_verdict=order.get("ai_verdict"),
            ai_reason=order.get("ai_reason")) | (option or {}))

        self.sync_core(sym)

    def sync_core(self, sym):
        """Core additions share the tightest active stop. Keep per-fill cost bases for attribution."""
        lots = self.lots.get(sym, ())
        if len(lots) < 2 or lots[0]["playbook"] != "spy_core":
            return
        tightest = max((lot["state"] for lot in lots), key=lambda state: state.stop)
        done = any(lot["state"].breakeven_done for lot in lots)
        for lot in lots:
            # Each lot keeps its own high since entry. An older peak must not move a newer lot to break-even.
            lot["state"] = replace(lot["state"], stop=tightest.stop, stop_reason=tightest.stop_reason,
                                   breakeven_done=done)

    def stop_at_open(self, sym, opening, time):
        """Sell the lots whose stop this open has already passed. True if any was sold."""
        passed = [lot for lot in self.lots[sym] if lot["playbook"] != "defensive" and opening <= lot["state"].stop]
        for lot in passed:
            lot["low_water"] = min(lot["low_water"], opening)
            self._sell(lot, opening, lot["state"].remaining_quantity, time, lot["state"].stop_reason, False)
            self.lots[sym].remove(lot)
        if not self.lots[sym]:
            del self.lots[sym]
        return bool(passed)

    def _sell(self, lot, reference, qty, time, reason, trim):
        sym, state, mult = lot["symbol"], lot["state"], lot["multiplier"]
        if mult == 100:
            spread, slip = max(.01, reference * .015) * self.cost_mult, 0.
        else:
            spread, slip = stock_friction(self.profiles[sym], reference, self.cost_mult)
        spread = min(spread, max(0., reference - .01))
        slip = min(slip, max(0., reference - .01 - spread))
        fill = reference - spread - slip
        fee = 0. if mult == 100 else sell_fees(qty, fill)
        self.cash += qty * fill * mult - fee
        self._charge(qty * mult, reference, spread, slip, fee)
        distribution = lot["dividend"] * qty
        realized = (fill - state.entry_price) * qty * mult - fee + distribution
        cost = (spread + slip + lot["entry_spread"] + lot["entry_slip"]) * qty * mult + fee
        unit = max(1e-9, state.initial_risk_per_unit)
        minutes = (datetime.fromisoformat(time) - datetime.fromisoformat(lot["entry_time"])).total_seconds() / 60
        self.trades.append(dict(
            entry_id=lot["entry_id"], symbol=sym, instrument=lot["instrument"], playbook=lot["playbook"],
            side="long", entry_time=lot["entry_time"], exit_time=time, entry_price=round(state.entry_price, 6),
            exit_price=round(fill, 6), quantity=qty, is_trim=int(trim),
            trim_level=state.scaled_levels_done if trim else 0, realized_pnl=round(realized, 8),
            gross_pnl=round(realized + cost, 8), trading_costs=round(cost, 8), dividend=round(distribution, 8),
            risk_dollars=qty * mult * unit, r_multiple=round(realized / (qty * mult * unit), 4),
            mfe_r=round(max(0., (state.high_water - state.entry_price) / unit), 3),
            mae_r=round(max(0., (state.entry_price - lot["low_water"]) / unit), 3),
            holding_minutes=minutes, regime=lot["regime"], cluster=cluster(sym), signal_strength=lot["strength"],
            exit_reason=reason, ai_verdict=lot["ai_verdict"], ai_reason=lot["ai_reason"]))

    def reduce(self, symbol, mark, time, reason, quantity=None):
        """Allocator and window-end sales consume older lots first."""
        remaining = self.units(symbol) if quantity is None else quantity
        for lot in list(self.lots[symbol]):
            if remaining <= 0:
                break
            state = lot["state"]
            qty = min(remaining, state.remaining_quantity)
            partial = qty < state.remaining_quantity
            lot["state"] = replace(state, remaining_quantity=state.remaining_quantity - qty,
                                   scaled_levels_done=state.scaled_levels_done + int(reason == "scale_out"))
            self._sell(lot, mark(lot), qty, time, reason, partial)
            remaining -= qty
            if not partial:
                self.lots[symbol].remove(lot)
        if not self.lots[symbol]:
            del self.lots[symbol]

    def step(self, lot, bar, closed, bounds, *, atr=None, **context):
        if lot["playbook"] == "defensive":
            return
        sym, profile = lot["symbol"], lot["profile"]
        lot["low_water"] = min(lot["low_water"], bar["low"])
        if atr and atr > 0:
            lot["atr"] = atr
        ctx = {"now": closed, "atr": lot["atr"], **context}
        if bounds and profile.flatten == "session_close":
            ctx["session_close"] = bounds[1] - timedelta(minutes=5)
        if lot.get("time_cutoff"):
            ctx["time_cutoff"] = lot["time_cutoff"]
        before = lot["state"]
        actions, lot["state"] = exits.step(profile, before, bar, ctx)
        deferred = None
        if actions and actions[-1].reason in ("signal_reversal", "regime_exit"):
            # Only known at this close. Keep any prior intrabar trims and
            # execute the remaining shares at the next tradable open.
            deferred = actions[-1].reason
            actions = actions[:-1]
            lot["state"] = exits.apply_actions(profile, before, bar, actions)
        for action in actions:
            if action.kind in ("reduce", "exit") and action.quantity:
                self._sell(lot, action.price or bar["close"], action.quantity,
                           closed.strftime("%Y-%m-%dT%H:%M:%SZ"), action.reason or action.kind, action.kind == "reduce")
        if not lot["state"].remaining_quantity:
            self.lots[sym].remove(lot)
            if not self.lots[sym]:
                del self.lots[sym]
        return deferred
