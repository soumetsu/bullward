"""One long option at a time per underlying. The analyst can decline any candidate."""
from dataclasses import replace
from datetime import datetime, UTC
from decimal import Decimal
from uuid import uuid4
from . import venues, option_chain, risk
from .paper import transaction
from .workspace import workspace

RULES = ("Options mode replaces stock orders. Review the proposed contract, premium, quote delay and portfolio size. "
         "Only approve the supplied option_plan action or abstain using wait. On an up cross open a long call, "
         "on a down cross open a long put when flat. "
         "No writing. Reject unsupported or unaffordable orders. A buy option_plan carries a deterministic "
         "exit_plan (hard stop, take-profit, trailing stop, time cutoff) and risk-based quantity; do not alter them.")

# Long-premium exit defaults (fractions of premium). 0DTE uses tighter targets.
EXIT_DEFAULTS = {"stop_pct": 0.35, "take_profit_pct": 0.50, "trail_pct": 0.20}
ZERO_DTE_EXIT_DEFAULTS = {"stop_pct": 0.25, "take_profit_pct": 0.30, "trail_pct": 0.15}


def account(db,book,symbol,refresh=False):
    p=next(p for p in workspace(db)["portfolios"] if p["id"]==book)
    if refresh and (datetime.now(UTC)-datetime.fromisoformat(p["synced"])).total_seconds()>45:
        venues.refresh(db,book)
        p=next(p for p in workspace(db)["portfolios"] if p["id"]==book)
    return dict(book=book,cash=p["cash"],value=p["value"],positions=p["position_details"],
                shares=next((int(x["shares"]) for x in p["positions"] if x["symbol"]==symbol),0),
                venue="Webull paper" if p.get("webull") else "Local simulation",
                option_power=p.get("option_power",p["cash"]),as_of=p.get("synced",venues.now()))


def select_contract(contracts, desired, spot, *, now, spot_time_ms=None, allow_0dte=False,
                    limits=risk.OPTION_LIMITS, zero_dte_limits=risk.ZERO_DTE_LIMITS,
                    entry_cutoff=risk.ZERO_DTE_ENTRY_CUTOFF, require_delta=False):
    """Pure Tier 1 leg selection: nearest-to-spot contract of ``desired`` kind passing every gate.

    Returns (quote or None, gate result dict for the chosen quote, {symbol: [reject codes]}).
    """
    rejected, passing = {}, []
    for q in contracts:
        if q.get("kind") != desired:
            continue
        reasons = risk.expiry_gate(q["expiry"], now, entry_cutoff)
        zero = risk.is_zero_dte(q["expiry"], now)
        if zero and not allow_0dte and not reasons:
            reasons = [risk.Reject("zero_dte_disabled", "0DTE entries are disabled for this run.")]
        if reasons:
            rejected[q["symbol"]] = [r.code for r in reasons]
            continue
        if require_delta:
            delta = risk._num(q.get("delta"))
            if delta is None or not 0 < abs(delta) <= 1 or (delta > 0) != (desired == "CALL"):
                rejected[q["symbol"]] = ["option_delta_unavailable"]
                continue
        gate = risk.entry_gates(q, now=now, spot_time_ms=spot_time_ms, limits=zero_dte_limits if zero else limits)
        if gate.ok:
            passing.append((q, gate))
        else:
            rejected[q["symbol"]] = list(gate.codes)
    if not passing:
        return None, None, rejected
    q, gate = min(passing, key=lambda item: (abs(item[0]["strike"] - spot), item[0]["expiry"]))
    return q, gate.to_dict(), rejected


def size_and_plan(q, price, equity, *, risk_pct, now, buying_power=None, max_contracts=None, exits=None,
                  max_position_pct=risk.DEFAULT_MAX_POSITION_PCT, scalp=None):
    """Risk-sized contract count and exit plan for a long option bought at ``price``.

    Contracts = floor((Equity * RiskPct) / ((StopDistance + Slippage) * 100)), capped by premium buying
    power, ``max_position_pct`` of equity in premium and ``max_contracts``. Scalp distances come from the
    profile and frozen premium ATR, while legacy plans size from their fixed percentage hard stop.
    Returns quantity zero when the candidate cannot be traded within these limits.
    """
    zero = risk.is_zero_dte(q["expiry"], now)
    rules = dict(ZERO_DTE_EXIT_DEFAULTS if zero else EXIT_DEFAULTS, **(exits or {}))
    bid, ask = risk._num(q.get("bid")), risk._num(q.get("ask"))
    slippage = max(0.01, round((ask - bid) / 2, 4)) if bid and ask and ask >= bid else 0.01
    if scalp:
        # A first-order premium move per share, using the Greek on the gated entry quote.
        atr = scalp["underlying_atr"] * abs(float(q["delta"]))
        profile = scalp["profile"]
        stop = atr * profile.stop_atr
        if stop >= float(price) or float(price) <= .01:
            return dict(quantity=0, sizing={"reason": "The scalp ATR stop leaves no executable premium stop."})
        plan = risk.build_exit_plan(
            price, stop_distance=stop, take_profit=float(price) + atr * profile.target_atr if profile.target_atr else None,
            trail_distance=atr * profile.trail_atr if profile.trail_atr else None,
            time_cutoff=scalp["time_cutoff"], expiry=q["expiry"], now=now)
        plan = replace(plan, premium_atr=atr, max_hold_seconds=scalp["max_hold_seconds"],
                       breakeven_after_r=profile.breakeven_after_r, flatten_on_event=profile.event_exit == "flatten")
        if bid is not None and bid <= plan.active_stop(float(price))[0]:
            return dict(quantity=0, sizing={"reason": "The current bid already touches the scalp option stop."})
    else:
        plan = risk.build_exit_plan(price, stop_pct=rules["stop_pct"], take_profit_pct=rules.get("take_profit_pct"),
                                    trail_pct=rules.get("trail_pct"), expiry=q["expiry"], now=now)
    # A trail can already be active at the fill. Size against the same effective stop
    # that the monitor will use on the first quote.
    stop = round(float(price) - (plan.active_stop(float(price))[0] if scalp else plan.stop_loss), 10)
    sized = risk.size_entry(equity, risk_pct, stop, price=price, cash=buying_power, slippage=slippage,
                            multiplier=risk.OPTION_MULTIPLIER, max_position_pct=max_position_pct,
                            max_quantity=max_contracts)
    qty = sized["quantity"]
    sizing = dict(sized, equity=str(equity), stop_distance=stop, slippage=slippage,
                  max_loss=sized["dollars_at_risk"], instrument="option")
    return dict(quantity=qty, risk_quantity=sized["risk_quantity"], exit_plan=plan, sizing=sizing)


def _spot_time(chain, symbol):
    if chain.get("spot_time"):
        return chain["spot_time"]
    try:
        from . import webull
        return webull.snapshot(symbol)["time"]
    except Exception:
        return None


def candidate(db,facts,now=None,*,scalp=None):
    now=now or datetime.now(UTC)
    signal=facts["sma"]["crossover"]
    if signal not in ("up","down"):
        return {"reason":"No crossover."}
    symbol=facts["symbol"]
    desired="CALL" if signal=="up" else "PUT"
    account=facts["account"]
    held=[(option_chain.contract(p["symbol"]),int(p["shares"])) for p in account["positions"]
          if p.get("instrument")=="OPTION" and option_chain.contract(p["symbol"])["underlying"]==symbol]
    if held:
        return {"reason": "An option position already exists on this ticker."}
    allow_0dte=bool(facts.get("allow_0dte")) and risk.zero_dte_entry_allowed(now)
    chain=option_chain.chain(db,symbol,count=5)
    contracts=list(chain["contracts"])
    if allow_0dte and risk.to_eastern(now).date().isoformat() in chain.get("dates",[]):
        today=option_chain.chain(db,symbol,expiry=risk.to_eastern(now).date().isoformat(),count=5)
        contracts+=today["contracts"]
    q,gate,rejected=select_contract(contracts,desired,chain["spot"],now=now,
                                    spot_time_ms=_spot_time(chain,symbol),allow_0dte=allow_0dte,
                                    require_delta=bool(scalp))
    if not q:
        codes=sorted({c for v in rejected.values() for c in v})
        return {"reason":"No contract passed the liquidity and freshness gates"+(f": {', '.join(codes)}." if codes else "."),
                "rejected":rejected}
    side="BUY"
    price=option_chain.executable(q,side)
    level=facts.get("risk_level","balanced")
    risk_pct=float(facts.get("risk_pct") or risk.RISK_PCT.get(level,risk.RISK_PCT["balanced"]))
    power=min(Decimal(str(account["cash"])),Decimal(str(account["option_power"])))
    sized=size_and_plan(q,price,account["value"],risk_pct=risk_pct,now=now,buying_power=power,
                        max_contracts=facts.get("max_contracts"),exits=facts.get("option_exits"),
                        max_position_pct=facts.get("max_position_pct",risk.DEFAULT_MAX_POSITION_PCT), scalp=scalp)
    qty=sized["quantity"]
    if qty<=0:
        reason=sized["sizing"].get("reason") or "Risk budget is smaller than one contract's stop loss."
        if sized["sizing"].get("limited_by")=="cash":
            reason="Insufficient premium buying power."
        return {"reason":reason,"sizing":sized["sizing"]}
    extra=dict(exit_plan=sized["exit_plan"].to_dict(),sizing=sized["sizing"],gates=gate,
               zero_dte=sized["exit_plan"].zero_dte)
    return dict(action="buy", quantity=qty, code=q["symbol"], limit=str(price), premium=str(price * 100 * qty),
                quote={k: v for k, v in q.items() if k != "history"}, **extra)


def exit_check(plan, bar, *, now=None, high_water=None):
    """Tier 1 wrapper for the engine: evaluate a stored option_plan['exit_plan'] against a bar/quote."""
    return risk.evaluate_exit(plan, bar, now=now, high_water=high_water).to_dict()


def route(db,job,facts,action,qty):
    try:
        plan=facts.get("option_plan")
        code=plan["code"] if plan else facts["symbol"]
        limit=Decimal(plan["limit"] if plan else str(facts["close"])).quantize(Decimal(".01"))
        status,reason=venues.submit(db,facts["account"]["book"],code,bool(plan),
                                    "BUY" if action=="buy" else "SELL",qty,limit,uuid4().hex,job)
    except Exception as exc:
        status,reason="skipped",str(exc) if isinstance(exc,ValueError) else "Paper routing failed. Check history before retrying."
    with transaction(db) as c:
        c.execute("UPDATE paper_automation_jobs SET status=?,reason=? WHERE id=? AND status='routing'",(status,reason,job))
