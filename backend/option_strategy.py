"""One long option at a time per underlying. The analyst can decline any candidate."""
from datetime import datetime, UTC
from decimal import Decimal
from uuid import uuid4
from . import venues, option_chain, risk
from .paper import transaction
from .workspace import workspace

RULES = ("Options mode replaces stock orders. Review the proposed contract, premium, quote delay and portfolio size. "
         "Only approve the supplied option_plan action or abstain using wait. On an up cross open a long call, "
         "on a down cross open a long put. Exit an opposite holding before opening anything else. "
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
                    entry_cutoff=risk.ZERO_DTE_ENTRY_CUTOFF):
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
                  max_position_pct=risk.DEFAULT_MAX_POSITION_PCT):
    """Risk-sized contract count and exit plan for a long option bought at ``price``.

    Contracts = floor((Equity * RiskPct) / ((Premium * StopPct + Slippage) * 100)), capped by premium buying
    power, ``max_position_pct`` of equity in premium and ``max_contracts``. Returns dict(quantity,
    risk_quantity, exit_plan, sizing). ``quantity`` is 0 when nothing can be bought within risk.
    """
    zero = risk.is_zero_dte(q["expiry"], now)
    rules = dict(ZERO_DTE_EXIT_DEFAULTS if zero else EXIT_DEFAULTS, **(exits or {}))
    bid, ask = risk._num(q.get("bid")), risk._num(q.get("ask"))
    slippage = max(0.01, round((ask - bid) / 2, 4)) if bid and ask and ask >= bid else 0.01
    stop = Decimal(str(price)) * Decimal(str(rules["stop_pct"]))
    sized = risk.size_entry(equity, risk_pct, stop, price=price, cash=buying_power, slippage=slippage,
                            multiplier=risk.OPTION_MULTIPLIER, max_position_pct=max_position_pct,
                            max_quantity=max_contracts)
    qty = sized["quantity"]
    plan = risk.build_exit_plan(float(price), side="long", stop_pct=rules["stop_pct"],
                                take_profit_pct=rules.get("take_profit_pct"), trail_pct=rules.get("trail_pct"),
                                expiry=q["expiry"], now=now)
    sizing = dict(sized, equity=str(equity), stop_distance=round(float(stop), 4), slippage=slippage,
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


def candidate(db,facts,now=None):
    now=now or datetime.now(UTC)
    signal=facts["sma"]["crossover"]
    if signal not in ("up","down"):
        return {"reason":"No crossover."}
    symbol=facts["symbol"]
    desired="CALL" if signal=="up" else "PUT"
    account=facts["account"]
    held=[(option_chain.contract(p["symbol"]),int(p["shares"])) for p in account["positions"]
          if p.get("instrument")=="OPTION" and option_chain.contract(p["symbol"])["underlying"]==symbol]
    opposite=next(((s,n) for s,n in held if s["kind"]!=desired),None)
    extra={}
    if opposite:
        # Exits are never blocked by entry liquidity gates.
        spec,qty=opposite
        q=option_chain.quotes(db,[spec["symbol"]])[spec["symbol"]]
        side="SELL"
    elif held:
        return {"reason":"Already holding this direction."}
    else:
        allow_0dte=bool(facts.get("allow_0dte")) and risk.zero_dte_entry_allowed(now)
        chain=option_chain.chain(db,symbol,count=5)
        contracts=list(chain["contracts"])
        if allow_0dte and risk.to_eastern(now).date().isoformat() in chain.get("dates",[]):
            today=option_chain.chain(db,symbol,expiry=risk.to_eastern(now).date().isoformat(),count=5)
            contracts+=today["contracts"]
        q,gate,rejected=select_contract(contracts,desired,chain["spot"],now=now,
                                        spot_time_ms=_spot_time(chain,symbol),allow_0dte=allow_0dte)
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
                            max_position_pct=facts.get("max_position_pct",risk.DEFAULT_MAX_POSITION_PCT))
        qty=sized["quantity"]
        if qty<=0:
            reason=sized["sizing"].get("reason") or "Risk budget is smaller than one contract's stop loss."
            if sized["sizing"].get("limited_by")=="cash":
                reason="Insufficient premium buying power."
            return {"reason":reason,"sizing":sized["sizing"]}
        extra=dict(exit_plan=sized["exit_plan"].to_dict(),sizing=sized["sizing"],gates=gate,
                   zero_dte=sized["exit_plan"].zero_dte)
    price=option_chain.executable(q,side)
    if side=="BUY" and price*100*qty>min(Decimal(account["cash"]),Decimal(account["option_power"])):
        return {"reason":"Insufficient premium buying power."}
    return dict(action=side.lower(),quantity=qty,code=q["symbol"],limit=str(price),premium=str(price*100*qty),
                quote={k:v for k,v in q.items() if k!="history"},**extra)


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
