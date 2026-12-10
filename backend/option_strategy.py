"""One long option at a time per underlying. The analyst can decline any candidate."""
from datetime import datetime, UTC
from decimal import Decimal
from uuid import uuid4
from . import venues, option_chain
from .paper import transaction
from .workspace import workspace

RULES = ("Options mode replaces stock orders. Review the proposed contract, premium, quote delay and portfolio size. "
         "Only approve the supplied option_plan action or abstain using wait. On an up cross open a long call, "
         "on a down cross open a long put. Exit an opposite holding before opening anything else. "
         "No writing. Reject unsupported or unaffordable orders.")


def account(db,book,symbol,refresh=False):
    p=next(p for p in workspace(db)["portfolios"] if p["id"]==book)
    if refresh and (datetime.now(UTC)-datetime.fromisoformat(p["synced"])).total_seconds()>45:
        venues.refresh(db,book)
        p=next(p for p in workspace(db)["portfolios"] if p["id"]==book)
    return dict(book=book,cash=p["cash"],value=p["value"],positions=p["position_details"],
                shares=next((int(x["shares"]) for x in p["positions"] if x["symbol"]==symbol),0),
                venue="Webull paper" if p.get("webull") else "Local simulation",
                option_power=p.get("option_power",p["cash"]),as_of=p.get("synced",venues.now()))


def candidate(db,facts):
    signal=facts["sma"]["crossover"]
    if signal not in ("up","down"):
        return {"reason":"No crossover."}
    symbol=facts["symbol"]
    desired="CALL" if signal=="up" else "PUT"
    account=facts["account"]
    held=[(option_chain.contract(p["symbol"]),int(p["shares"])) for p in account["positions"]
          if p.get("instrument")=="OPTION" and option_chain.contract(p["symbol"])["underlying"]==symbol]
    opposite=next(((s,n) for s,n in held if s["kind"]!=desired),None)
    if opposite:
        spec,qty=opposite
        q=option_chain.quotes(db,[spec["symbol"]])[spec["symbol"]]
        side="SELL"
    elif held:
        return {"reason":"Already holding this direction."}
    else:
        chain=option_chain.chain(db,symbol,count=5)
        choices=[q for q in chain["contracts"] if q["kind"]==desired and q["expiry"]>option_chain.today().isoformat()
                 and float(q.get("bid") or 0)>0 and float(q.get("ask") or 0)>0]
        if not choices:
            return {"reason":"No two-sided standard contract beyond today."}
        q=min(choices,key=lambda r:abs(r["strike"]-chain["spot"]))
        side="BUY"
        qty=facts["order_size"]
    price=option_chain.executable(q,side)
    if side=="BUY" and price*100*qty>min(Decimal(account["cash"]),Decimal(account["option_power"])):
        return {"reason":"Insufficient premium buying power."}
    return dict(action=side.lower(),quantity=qty,code=q["symbol"],limit=str(price),premium=str(price*100*qty),
                quote={k:v for k,v in q.items() if k!="history"})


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
