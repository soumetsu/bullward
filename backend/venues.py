"""Paper venues. Only the fixed Webull sandbox can receive an external order."""
import asyncio
from datetime import datetime, UTC
from decimal import Decimal as D
from hashlib import sha256
import json
from threading import RLock
from uuid import uuid4

from . import option_chain as options, webull
from .paper import transaction, MAX_DECISION_AGE

lock = RLock()  # Compatibility name; used only for short local account-link mutations.
_order_locks_guard = RLock()
_order_locks = {}
TERMINAL_ORDER_STATUSES = ("filled", "cancelled", "canceled", "rejected", "expired", "failed")
now = lambda: datetime.now(UTC).isoformat()


def order_key(code, option):
    return ("OPTION" if option else "EQUITY", code)


def symbol_order_lock(book, code, option):
    """Serialize one instrument without blocking unrelated symbols in the account."""
    key = (book, *order_key(code, option))
    with _order_locks_guard:
        return _order_locks.setdefault(key, RLock())


def remote_order_open(data, code, option):
    return list(order_key(code,option)) in data.get("open_order_keys",())


def unresolved_ticket(connection, book, code):
    placeholders=",".join("?" for _ in TERMINAL_ORDER_STATUSES)
    return bool(connection.execute(
        f"SELECT 1 FROM tickets WHERE book=? AND code=? AND status NOT IN ({placeholders})",
        (book,code,*TERMINAL_ORDER_STATUSES)).fetchone())


def option_baseline(c,book,cutoff):
    cash=D(0)
    held={}
    for r in c.execute("SELECT * FROM tickets WHERE book=? AND status='filled' AND submitted<?",(book,cutoff)):
        n=r["qty"]*(1 if r["side"]=="BUY" else -1)
        held[r["code"]]=held.get(r["code"],0)+n
        cash-=100*n*D(r["price"])
    for code,n in held.items():
        if n:
            if not exists(c,"option_marks"):
                return None
            row=c.execute("SELECT mark FROM option_marks WHERE code=? AND seen<? ORDER BY seen DESC LIMIT 1",(code,cutoff)).fetchone()
            if not row:
                return None
            cash+=100*n*D(row[0])
    return cash


def exists(c,name):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())


def linked(c,book):
    return exists(c,"sandbox_book") and c.execute("SELECT * FROM sandbox_book WHERE book=?",(book,)).fetchone()


def sandbox(path,params,body=None):
    return webull._market_request("/trading/"+path,params,body,paper=True)


def identity():
    accounts=[r for r in sandbox("accounts/list",{}) if r.get("account_class")=="INDIVIDUAL_CASH"]
    if len(accounts)!=1:
        raise ValueError("Expected exactly one Webull Individual Cash paper account.")
    key=accounts[0]["account_id"]
    return key,sha256(key.encode()).hexdigest()


def option_code(entry):
    """OCC code for a Webull option position or order. Webull often leaves option_symbol empty and reports
    the underlying in symbol, with expiry, type and strike only on the single leg."""
    if entry.get("option_symbol"):
        return entry["option_symbol"]
    legs=entry.get("legs") or []
    if len(legs)!=1:
        raise ValueError("Only single-leg option positions are supported.")
    leg=legs[0]
    root=(leg.get("symbol") or entry.get("symbol") or "").upper()
    expiry=datetime.strptime(leg["option_expire_date"],"%Y-%m-%d").strftime("%y%m%d")
    side={"CALL":"C","PUT":"P"}[str(leg["option_type"]).upper()]
    strike=D(str(leg.get("option_exercise_price") or leg["strike_price"]))
    code=f"{root}{expiry}{side}{int(strike*1000):08d}"
    options.contract(code)
    return code


def download(key,pending=()):
    params=dict(account_id=key)
    balance=sandbox("assets/balances/get",dict(params,total_asset_currency="USD"))
    usd=next(a for a in balance["account_currency_assets"] if a["currency"]=="USD")
    params["page_size"]="100"
    positions=sandbox("assets/positions/list",params)
    if len(positions)>=100:
        raise ValueError("Incomplete position list. Trading paused.")
    details=[]
    for p in positions:
        if p.get("currency")!="USD" or p["instrument_type"] not in ("OPTION","EQUITY") or D(p["quantity"])<0:
            raise ValueError("Only long USD equity and standard option positions are supported.")
        if p["instrument_type"]=="OPTION":
            p["symbol"]=option_code(p)
        details.append(dict(symbol=p["symbol"],shares=float(p["quantity"]),basis=p["cost"],gain=p["unrealized_profit_loss"],
                            price=p["last_price"],value=p["market_value"],instrument=p["instrument_type"],source="Webull paper"))
    history=sandbox("orders/historical-orders/list",params)
    opened=sandbox("orders/open-orders/list",params)
    groups={(g.get("client_combo_order_id") or g.get("client_order_id")):g for g in history.get("data",[])}
    for group in opened["data"]:
        groups[group.get("client_combo_order_id") or group.get("client_order_id")]=group
    for ref in pending:
        try:
            detail=sandbox("orders/get",dict(account_id=key,client_order_id=ref))
            if detail.get("client_order_id")==ref and detail.get("orders"):
                groups[ref]=detail
        except webull.WebullError:
            pass  # Keep the durable fence if Webull cannot confirm the outcome.
    orders=[]
    for group in groups.values():
        for o in group["orders"]:
            orders.append(dict(ref=group.get("client_combo_order_id") or o.get("client_order_id") or group.get("client_order_id"),code=option_code(o) if o.get("instrument_type")=="OPTION" or o.get("option_symbol") else o["symbol"],side=o.get("side") or
                next(iter(o.get("legs") or [{}])).get("side","Order"),qty=o.get("total_quantity"),
                price=o.get("filled_price"),submitted=o.get("place_time_at"),status=o["status"].lower()))
    open_order_keys = []
    for group in opened["data"]:
        for order in group.get("orders") or (group,):
            option_symbol = order.get("option_symbol")
            instrument = order.get("instrument_type") or ("OPTION" if option_symbol else "EQUITY")
            symbol = option_code(order) if instrument == "OPTION" else order.get("symbol")
            if symbol and instrument in ("EQUITY", "OPTION"):
                open_order_keys.append([instrument, symbol])
    return dict(cash=usd["cash_balance"],buying_power=usd["buying_power"],option_power=usd["option_buying_power"],
                value=usd["net_liquidation_value"],day_change=usd["day_profit_loss"],gain_loss=usd["unrealized_profit_loss"],
                position_details=details,broker_orders=orders,open_orders=len(opened["data"]),
                open_order_keys=open_order_keys,synced=now())


def save(c,book,data):
    previous = linked(c, book)
    if previous:
        _keep_sell_profit(data, json.loads(previous["snapshot"]))
    c.execute("UPDATE sandbox_book SET snapshot=? WHERE book=?",(json.dumps(data),book))
    c.execute("UPDATE paper_accounts SET cash=? WHERE id=?",(data["cash"],book))
    for order in data["broker_orders"]:
        row=c.execute("SELECT job FROM tickets WHERE book=? AND id=?",(book,order["ref"])).fetchone()
        if row:
            status=order["status"]
            c.execute("UPDATE tickets SET status=? WHERE id=?",(status,order["ref"]))
            if row[0]:
                c.execute("UPDATE paper_automation_jobs SET status=?,reason=? WHERE id=?",
                          (status,"Webull paper · "+order["code"]+" · "+str(order["price"] or status),row[0]))


def _keep_sell_profit(data, previous):
    """Use the last broker basis only when one sale accounts for the full position change."""
    old_orders = {order["ref"]: order for order in previous.get("broker_orders", [])}
    old_positions = {position["symbol"]: position for position in previous.get("position_details", [])}
    new_positions = {position["symbol"]: position for position in data.get("position_details", [])}
    changes = {}
    for order in data["broker_orders"]:
        old = old_orders.get(order["ref"], {})
        if order["status"] == "filled" and old.get("status") == "filled":
            if old.get("realized_pnl") is not None and old.get("price") == order["price"]:
                order["realized_pnl"] = old["realized_pnl"]
        elif order["status"] == "filled" or order["status"] == "partially_filled":
            changes.setdefault(order["code"], []).append((order, old))
    for code, orders in changes.items():
        if len(orders) != 1 or code not in old_positions:
            continue
        order, old = orders[0]
        if order["side"] != "SELL" or order["status"] != "filled" or old.get("status") == "partially_filled":
            continue
        before = old_positions[code]
        try:
            held = D(str(before["shares"]))
            remaining = D(str(new_positions.get(code, {}).get("shares", 0)))
            quantity = D(str(order["qty"]))
            basis = D(str(before["basis"]))
            price = D(str(order["price"]))
            if all(value.is_finite() for value in (held, remaining, quantity, basis, price)) and (
                quantity > 0 and held - remaining == quantity and remaining >= 0 and basis > 0 and price > 0
            ):
                multiplier = 100 if before.get("instrument") == "OPTION" else 1
                order["realized_pnl"] = str(quantity * (price * multiplier - basis / held))
        except ArithmeticError:
            continue


def link(db,profile):
    from .workspace import _add_portfolio,PortfolioSettings
    key,fp=identity()
    data=download(key)
    with lock:
        with transaction(db) as c:
            old=c.execute("SELECT book FROM sandbox_book WHERE fingerprint=?",(fp,)).fetchone()
            if old:
                book=old[0]
                if not c.execute("SELECT 1 FROM paper_portfolios WHERE id=? AND profile_id=?",(book,profile)).fetchone():
                    raise ValueError("This sandbox account is linked to another profile.")
            else:
                book=str(uuid4())
                _add_portfolio(c,profile,PortfolioSettings(name="Webull Paper · Individual Cash",symbol="◡"),book,data["value"])
                c.execute("INSERT INTO sandbox_book VALUES (?,?,?)",(book,fp,"{}"))
            save(c,book,data)
            return book


def refresh(db,book):
    key,fp=identity()
    with transaction(db) as c:
        if not linked(c,book) or linked(c,book)["fingerprint"]!=fp:
            raise ValueError("Sandbox identity changed.")
        pending=[r[0] for r in c.execute("SELECT id FROM tickets WHERE book=? AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')",(book,))]
    data=download(key,pending)
    with transaction(db) as c:
        if not linked(c,book) or linked(c,book)["fingerprint"]!=fp:
            raise ValueError("Sandbox identity changed. Relink before trading.")
        save(c,book,data)
    return key,data


def decorate(c,p):
    book=p["id"]
    row=linked(c,book)
    if row:
        data=json.loads(row["snapshot"])
        p.update(data,webull=True,estimated=False,since_import=False,total_contributed="0")
        base=D(p["value"])-D(p["day_change"])
        p["day_change_percent"]=float(100*D(p["day_change"])/base) if base>0 else None
    elif exists(c,"contracts"):
        for r in c.execute("SELECT * FROM contracts WHERE book=?",(book,)):
            value=D(r["mark"])*100*r["qty"]
            p["position_details"].append(dict(symbol=r["code"],shares=r["qty"],instrument="OPTION",price=r["mark"],
                value=str(value),basis=r["basis"],gain=str(value-D(r["basis"])),observed_at=r["seen"],source="Last option mark"))
            p["estimated"]=True
    p["positions"]=[dict(symbol=x["symbol"],shares=x["shares"],instrument=x.get("instrument","EQUITY")) for x in p["position_details"]]
    p["tickets"]=[]
    if exists(c,"tickets"):
        ids={r[0] for r in c.execute("SELECT id FROM tickets WHERE book=? AND job IS NOT NULL",(book,))}
        for order in p.get("broker_orders",[]):
            order["automated"]=order.get("ref") in ids
        seen={o.pop("ref",None) for o in p.get("broker_orders",[])}
        p["tickets"]=[dict({k:r[k] for k in ("code","side","qty","price","status","submitted")},automated=r["id"] in ids) for r in
                      c.execute("SELECT * FROM tickets WHERE book=? ORDER BY submitted DESC LIMIT 100",(book,)) if r["id"] not in seen]
    p["tickets"]+=p.pop("broker_orders",[])
    p["tickets"].sort(key=lambda o:o.get("submitted") or "",reverse=True)


def poll(db):
    with transaction(db) as c:
        books=[r[0] for r in c.execute("SELECT book FROM sandbox_book")]
        codes=[r[0] for r in c.execute("SELECT DISTINCT code FROM contracts")]
    for book in books:
        try:
            refresh(db,book)
        except Exception:
            continue  # Retain timestamped last success. Submission always requires a fresh read.
    if codes:
        for code,q in options.quotes(db,codes).items():
            if q.get("bid") is not None and q["time"]:
                with transaction(db) as c:
                    c.execute("UPDATE contracts SET mark=?,seen=? WHERE code=?",
                              (q["bid"],datetime.fromtimestamp(q["time"]/1000,UTC).isoformat(),code))


async def monitor(db):
    while True:
        try:
            await asyncio.to_thread(poll,db)
        except Exception:
            pass
        await asyncio.sleep(30)


def payload(code,option,side,qty,price,ref):
    order=dict(client_order_id=ref,combo_type="NORMAL",order_type="LIMIT",limit_price=str(price),quantity=str(qty),
               side=side,time_in_force="DAY",entrust_type="QTY",instrument_type="EQUITY",market="US",symbol=code,
               support_trading_session="CORE")
    if option:
        spec=options.contract(code)
        order.pop("support_trading_session")
        order.update(instrument_type="OPTION",symbol=spec["underlying"],option_strategy="SINGLE",
            legs=[dict(side=side,quantity=str(qty),symbol=spec["underlying"],strike_price=str(spec["strike"]),
                       option_expire_date=spec["expiry"],instrument_type="OPTION",option_type=spec["kind"],market="US")])
    return order


def _child_ref(ref, suffix):
    if not isinstance(ref, str) or not ref:
        raise ValueError("A client order reference is required.")
    return ref[:32-len(suffix)] + suffix


def _positive_price(value, name):
    try:
        price = D(str(value))
    except Exception:
        raise ValueError(f"Invalid {name}.") from None
    if not price.is_finite() or price <= 0:
        raise ValueError(f"Invalid {name}.")
    return str(price)


def oco_payload(code, side, qty, take_profit, stop_loss, ref):
    """Build an equity OCO close payload without account identifiers or I/O."""
    if side not in ("BUY", "SELL") or type(qty) is not int or qty < 1:
        raise ValueError("Invalid OCO side or quantity.")
    take = payload(code,False,side,qty,_positive_price(take_profit,"take-profit price"),_child_ref(ref,"-tp"))
    take["combo_type"] = "OCO"
    stop = payload(code,False,side,qty,_positive_price(stop_loss,"stop-loss price"),_child_ref(ref,"-sl"))
    stop.update(combo_type="OCO",order_type="STOP_LOSS",stop_price=stop.pop("limit_price"))
    return {"client_combo_order_id": ref[:32], "new_orders": [take, stop]}


def otoco_payload(code, side, qty, entry, take_profit, stop_loss, ref):
    """Build an equity entry plus server-side OCO exits without performing I/O."""
    if side != "BUY" or type(qty) is not int or qty < 1:
        raise ValueError("OTOCO currently supports long equity entries only.")
    master = payload(code,False,side,qty,_positive_price(entry,"entry price"),_child_ref(ref,"-en"))
    master["combo_type"] = "MASTER"
    exits = oco_payload(code,"SELL",qty,take_profit,stop_loss,ref)["new_orders"]
    for order in exits:
        order["combo_type"] = "OTOCO"
    return {"client_combo_order_id": ref[:32], "new_orders": [master, *exits]}


def bracket_payload(code, option, side, qty, entry, ref, bracket):
    """Validate and build an explicit OCO or OTOCO Webull paper payload."""
    if option:
        raise ValueError("Webull OCO/OTOCO brackets support equities only.")
    if not isinstance(bracket, dict):
        raise ValueError("Bracket settings must be an object.")
    kind = str(bracket.get("kind", "OTOCO")).upper()
    take_profit, stop_loss = bracket.get("take_profit"), bracket.get("stop_loss")
    if kind == "OTOCO":
        return otoco_payload(code,side,qty,entry,take_profit,stop_loss,ref)
    if kind == "OCO":
        return oco_payload(code,side,qty,take_profit,stop_loss,ref)
    raise ValueError("Bracket kind must be OCO or OTOCO.")


def check_job(c,job,book):
    if not job:
        return
    r=c.execute("""SELECT j.status,j.cutoff,r.enabled FROM paper_automation_jobs j JOIN paper_automation_runs r
                   ON r.id=j.run_id WHERE j.id=? AND j.book=?""",(job,book)).fetchone()
    if not r or not r["enabled"] or r["status"]!="routing" or datetime.now(UTC)-datetime.fromisoformat(r["cutoff"])>MAX_DECISION_AGE:
        raise ValueError("Stopped or expired before submission.")


def submit(db,book,code,option,side,qty,limit,ref,job=None,bracket=None):
    if side not in ("BUY","SELL") or type(qty)!=int or qty<1 or not limit.is_finite() or limit<=0:
        raise ValueError("Invalid side, quantity or limit.")
    with symbol_order_lock(book,code,option):
        with transaction(db) as c:
            remote=bool(linked(c,book))
            if not c.execute("SELECT 1 FROM paper_portfolios WHERE id=?",(book,)).fetchone():
                raise ValueError("Choose a paper portfolio.")
            if c.execute("SELECT 1 FROM tickets WHERE id=?",(ref,)).fetchone():
                raise ValueError("Already submitted. Check history.")
        if not option and len(code)>15:
            raise ValueError("Invalid equity symbol.")
        if option:
            spec=options.contract(code)
            if not any(r["symbol"]==code for r in options.listed(spec["underlying"],option_symbols=code)):
                raise ValueError("Standard contract unavailable.")
            q=options.quotes(db,[code]).get(code)
            if not q:
                raise ValueError("No option quote.")
            price=options.executable(q,side)
        if not remote:
            if bracket is not None:
                raise ValueError("Webull brackets require a linked Webull paper account.")
            if not option:
                raise ValueError("Use the local stock order ticket.")
            if (price>limit if side=="BUY" else price<limit):
                raise ValueError("Limit did not cross the displayed market. No resting order was created.")
            with transaction(db) as c:
                check_job(c,job,book)
                cash=D(c.execute("SELECT cash FROM paper_accounts WHERE id=?",(book,)).fetchone()[0])
                row=c.execute("SELECT qty,basis FROM contracts WHERE book=? AND code=?",(book,code)).fetchone()
                held,basis=(row[0],D(row[1])) if row else (0,D(0))
                cost=price*100*qty
                if side=="BUY":
                    if cash<cost:
                        raise ValueError("Insufficient cash for the premium.")
                    cash,held,basis=cash-cost,held+qty,basis+cost
                else:
                    if held<qty:
                        raise ValueError("Insufficient contracts. Short writing is disabled.")
                    cash,basis,held=cash+cost,basis*(held-qty)/held,held-qty
                if held:
                    c.execute("INSERT OR REPLACE INTO contracts VALUES (?,?,?,?,?,?)",
                              (book,code,held,str(basis),q.get("bid") or str(price),datetime.fromtimestamp(q["time"]/1000,UTC).isoformat()))
                else:
                    c.execute("DELETE FROM contracts WHERE book=? AND code=?",(book,code))
                c.execute("UPDATE paper_accounts SET cash=? WHERE id=?",(str(cash),book))
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",(ref,book,code,side,qty,str(price),"filled",now(),job))
                return "filled",f"{side} {qty} {code} at {price}"
        key,data=refresh(db,book)
        held=sum(D(str(x["shares"])) for x in data["position_details"] if x["symbol"]==code)
        power=min(D(data["cash"]),D(data["option_power" if option else "buying_power"]))
        if remote_order_open(data,code,option):
            raise ValueError("Resolve the outstanding Webull order for this instrument before submitting another.")
        if side=="SELL" and held<qty:
            raise ValueError("Insufficient Webull holdings.")
        if side=="BUY" and power<limit*qty*(100 if option else 1):
            raise ValueError("Insufficient Webull paper buying power.")
        order_body = (bracket_payload(code,option,side,qty,limit,ref,bracket)
                      if bracket is not None else {"new_orders":[payload(code,option,side,qty,limit,ref)]})
        body=json.dumps(dict(account_id=key,**order_body),separators=(",", ":")).encode()
        preview=sandbox("orders/preview",{},body)
        if not isinstance(preview,dict) or "estimated_cost" not in preview:
            raise ValueError("Webull preview did not confirm estimated cost.")
        with transaction(db) as c:
            check_job(c,job,book)
            if not linked(c,book) or linked(c,book)["fingerprint"]!=sha256(key.encode()).hexdigest():
                raise ValueError("The linked paper account changed.")
            if unresolved_ticket(c,book,code):
                raise ValueError("Previous Webull submission for this instrument is unresolved. Check sandbox history.")
            c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",(ref,book,code,side,qty,str(limit),"unconfirmed",now(),job))
        # Durable fence before the one outbound attempt. Never retry an ambiguous submission.
        try:
            reply=sandbox("orders/place",{},body)
            status="submitted" if reply else "unconfirmed"
        except webull.WebullError as e:
            status="rejected" if e.http_status in (400,401,403,417) else "unconfirmed"
        with transaction(db) as c:
            c.execute("UPDATE tickets SET status=? WHERE id=?",(status,ref))
        label = " bracket" if bracket is not None else ""
        return status,f"Webull paper · {side} {qty} {code}{label} limit {limit}. Check sandbox history."
