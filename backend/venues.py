"""Paper venues. Only the fixed Webull sandbox can receive an external order."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, UTC
from decimal import Decimal as D
from hashlib import sha256
import json
from threading import RLock
from uuid import uuid4

from . import option_chain as options, risk, webull
from .paper import transaction, MAX_DECISION_AGE

lock = RLock()  # Compatibility name; used only for short local account-link mutations.
_order_locks_guard = RLock()
_order_locks = {}
_dispatch_locks = {}
TERMINAL_ORDER_STATUSES = ("filled", "cancelled", "canceled", "rejected", "expired", "failed")
now = lambda: datetime.now(UTC).isoformat()


def order_key(code, option):
    return ("OPTION" if option else "EQUITY", code)


def symbol_order_lock(book, code, option):
    """Serialize one instrument without blocking unrelated symbols in the account."""
    key = (book, *order_key(code, option))
    with _order_locks_guard:
        return _order_locks.setdefault(key, RLock())


def entry_dispatch_lock(db, book):
    """Serialize the final automated BUY dispatch with Pause for its book."""
    with _order_locks_guard:
        return _dispatch_locks.setdefault((db.resolve(), book), RLock())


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
                price=o.get("filled_price"), filled_qty=o.get("filled_quantity"), filled_at=o.get("filled_time_at"),
                submitted=o.get("place_time_at"),status=o["status"].lower()))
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
    from .paper_automation import _reserve_routed_position, reconcile_entry_fill, reconcile_exit_fill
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
            reconcile_exit_fill(c, order)
            if row[0]:
                if order["side"] == "BUY" and (status == "filled" or (risk._num(order.get("filled_qty")) or 0) >= 1):
                    job = c.execute("SELECT run_id FROM paper_automation_jobs WHERE id=?", (row[0],)).fetchone()
                    if job:
                        _reserve_routed_position(c, job["run_id"], row[0], observed_fill=True)
                reconcile_entry_fill(c, order)
                c.execute("UPDATE paper_automation_jobs SET status=?,reason=? WHERE id=?",
                          (status,"Webull paper · "+order["code"]+" · "+str(order["price"] or status),row[0]))


def _executed_qty(order):
    filled = order.get("filled_qty")
    if filled is not None and str(filled).strip() != "":
        return D(str(filled))
    if order.get("status") == "filled":
        qty = order.get("qty")
        if qty is not None and str(qty).strip() != "":
            return D(str(qty))
    return D(0)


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
        try:
            old_exec = _executed_qty(old) if old else D(0)
            new_exec = _executed_qty(order)
            ambiguous = not (old_exec.is_finite() and new_exec.is_finite())
        except ArithmeticError:
            old_exec, new_exec, ambiguous = None, None, True
        if ambiguous or new_exec != old_exec or (
            order["status"] in ("filled", "partially_filled") and old.get("status") != order["status"]
        ):
            changes.setdefault(order["code"], []).append((order, old, old_exec, new_exec, ambiguous))
    for code, orders in changes.items():
        if len(orders) != 1 or code not in old_positions:
            continue
        order, old, old_exec, new_exec, ambiguous = orders[0]
        if ambiguous or order["side"] != "SELL" or order["status"] != "filled" or old_exec != 0:
            continue
        before = old_positions[code]
        try:
            held = D(str(before["shares"]))
            remaining = D(str(new_positions.get(code, {}).get("shares", 0)))
            quantity = D(str(order["qty"]))
            basis = D(str(before["basis"]))
            price = D(str(order["price"]))
            if all(value.is_finite() for value in (held, remaining, quantity, basis, price)) and (
                quantity > 0 and new_exec == quantity and held - remaining == quantity
                and remaining >= 0 and basis > 0 and price > 0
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


def cancel_paused_entries(db, book, key, data):
    """Cancel paused/stopped/expired entries and any outstanding remainder of a partial BUY."""
    from .paper_automation import _option_timing, _reader
    from . import standing

    moment = datetime.now(UTC)

    open_buys = {order["ref"]: (risk._num(order.get("filled_qty")) or 0) > 0 for order in data["broker_orders"]
                 if order["side"] == "BUY" and order["status"] not in TERMINAL_ORDER_STATUSES and order["ref"]}
    if not open_buys:
        return
    for ref, partially_filled in open_buys.items():
        with _reader(db) as connection:
            link = linked(connection, book)
            if not link or link["fingerprint"] != sha256(key.encode()).hexdigest():
                return
            entry = connection.execute(
                """SELECT r.enabled, r.paused_at, p.instrument, p.run, p.created_at, p.exit_plan, p.entry_job FROM tickets t
                   JOIN paper_automation_jobs j ON j.id=t.job JOIN paper_automation_runs r ON r.id=j.run_id
                   LEFT JOIN automation_positions p ON p.entry_ref=t.id
                   WHERE t.id=? AND t.book=? AND t.side='BUY'""", (ref, book)).fetchone()
            if not entry:
                continue
            cutoff = None
            if entry["instrument"] == "option":
                plan = risk.ExitPlan.from_dict(json.loads(entry["exit_plan"]))
                cutoff, _ = _option_timing(connection, entry, plan)
            if not (entry["paused_at"] or not entry["enabled"] or partially_filled or (cutoff and moment >= cutoff)
                    or standing.broker_cancel_due(connection, book, moment)):
                continue
        body = json.dumps(dict(account_id=key, client_order_id=ref), separators=(",", ":")).encode()
        try:
            sandbox("orders/cancel", {}, body)
        except webull.WebullError:
            continue  # The next poll reconciles status and retries any order still open.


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
            key, data = refresh(db,book)
            cancel_paused_entries(db, book, key, data)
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
    r=c.execute("""SELECT j.status,j.cutoff,r.enabled,r.paused_at FROM paper_automation_jobs j JOIN paper_automation_runs r
                   ON r.id=j.run_id WHERE j.id=? AND j.book=?""",(job,book)).fetchone()
    if not r or not r["enabled"] or r["paused_at"] or r["status"]!="routing" or datetime.now(UTC)-datetime.fromisoformat(r["cutoff"])>MAX_DECISION_AGE:
        raise ValueError("Stopped or expired before submission.")


def _check_automation_order(c, job, book, code, option, side, qty, quote=None, *, price=None):
    from . import paper_automation as pa

    if not job:
        return None
    check_job(c, job, book)
    row = c.execute("SELECT * FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()
    from . import scanner_exit
    target = scanner_exit.target_for_job(c, job)
    if target is not None:
        owned = scanner_exit.owned(c, row, "option", code, target=target) if option and side == "SELL" else None
        if owned is None or owned["quantity"] != qty:
            raise ValueError("Scanner exit ownership changed before the fill.")
        if not pa._live_option_quote(quote, pa.datetime.now(UTC)):
            raise ValueError("Scanner exit requires a fresh option bid.")
        return row
    snapshot = pa._snapshot(c, row["snapshot_id"])
    allowed = (snapshot or {}).get("facts", {}).get("allowed_order")
    instrument = "option" if option else "stock"
    if not allowed or (allowed["action"], allowed["code"], allowed["instrument"]) != (
            side.lower(), code, instrument) or qty > allowed["max_quantity"] or allowed["position_id"]:
        raise ValueError("Submission exceeds the frozen Python order authorization.")
    if side == "SELL":
        if pa._book_entry_position(c, book, row["symbol"]):
            raise ValueError("Managed exposure must be closed by the position's exit engine.")
        return row
    cfg = pa._entry_cfg(pa._settings(c, row["run_id"]), snapshot["facts"], connection=c,
                        run_id=row["run_id"], symbol=row["symbol"], interval=row["interval"])
    moment = pa.datetime.now(UTC)
    refusal = (pa._entry_refusal(c, book, row["symbol"], job=row) or pa._selection_entry_refusal(c, row, snapshot["facts"])
               or pa._overnight_refusal(cfg) or pa._entry_time_refusal(cfg, moment))
    if price is not None:
        refusal = refusal or pa._position_size_refusal(c, book, price, qty, option=option)
    if refusal:
        raise ValueError(refusal)
    if option:
        profile = pa._run_profile(cfg)
        data = (snapshot["facts"].get("option_plan") or {}).get("exit_plan")
        plan = risk.ExitPlan.from_dict(data) if data else None
        if profile and profile.horizon == "scalp":
            if plan is None or plan.premium_atr is None or (plan.time_cutoff and moment >= plan.time_cutoff):
                raise ValueError("The frozen scalp option exit plan is missing or past its cutoff.")
        expiry = options.contract(code)["expiry"]
        failures = risk.expiry_gate(expiry, moment)
        zero = risk.is_zero_dte(expiry, moment)
        if failures or (zero and not cfg["allow_0dte"]):
            raise ValueError(failures[0].message if failures else "0DTE entries are disabled.")
        session_window = pa._option_session_window(cfg, moment)
        if session_window and moment >= session_window[0]:
            raise ValueError(pa._entry_time_refusal(cfg, moment) or "Option entry is inside or past its session cutoff.")
        if not zero and cfg.get("option_expiry_cutoff") == "day_before":
            day_before_cut = risk.option_time_cutoff(expiry, mode="day_before", now=moment)
            if moment + pa.ENTRY_CUTOFF_LEAD >= day_before_cut.astimezone(UTC):
                raise ValueError("Option contract is within or past its 1-day-before-expiry flatten cutoff.")
        required_cutoff = pa._required_option_cutoff(cfg, expiry, moment)
        if plan is None:
            raise ValueError("The frozen option exit plan is missing.")
        if plan.time_cutoff is not None and moment >= plan.time_cutoff.astimezone(UTC):
            raise ValueError("The frozen option exit plan is past its flatten cutoff.")
        if required_cutoff is not None:
            if moment >= required_cutoff.astimezone(UTC):
                raise ValueError("The option's mandatory flatten cutoff has passed.")
            if plan.time_cutoff is None or plan.time_cutoff.astimezone(UTC) > required_cutoff.astimezone(UTC):
                raise ValueError("The frozen option exit plan misses a mandatory session or pre-expiry flatten cutoff.")
        limits = pa._tightened(risk.ZERO_DTE_LIMITS if zero else risk.OPTION_LIMITS, cfg["risk_overrides"])
        spot = pa._last_trade(c, row["symbol"])
        gates = risk.entry_gates(quote, now=moment, spot_time_ms=spot["source_time_ms"] if spot else None,
                                 limits=limits)
        if not gates.ok:
            raise ValueError("The current option quote failed entry gates: " + ", ".join(gates.codes))
        if profile and profile.horizon == "scalp":
            executable = risk._num(quote.get("ask"))
            stop = pa._rebase(plan, "option", executable).active_stop(executable)[0]
            if risk._num(quote.get("bid")) <= stop:
                raise ValueError("The current bid already touches the scalp option stop.")
    else:
        checked_qty, result = pa._live_stock_entry(c, row["symbol"], snapshot, cfg, risk.risk_level(c, book))
        if checked_qty < qty:
            raise ValueError(result if not checked_qty else "Current stock risk sizing is below the authorized order.")
    return row


def _same_underlying(code, ticker):
    return code == ticker or (code.startswith(ticker) and len(code) == len(ticker) + 15)


def submit(db,book,code,option,side,qty,limit,ref,job=None,bracket=None, *, protective=False,
           position_id=None):
    if side not in ("BUY","SELL") or type(qty)!=int or qty<1 or not limit.is_finite() or limit<=0:
        raise ValueError("Invalid side, quantity or limit.")
    with (nullcontext() if protective else symbol_order_lock(book,code,option)):
        with transaction(db) as c:
            remote=bool(linked(c,book))
            if remote and job:
                from . import scanner_exit
                if scanner_exit.target_for_job(c, job) is not None:
                    raise ValueError("Scanner exits require a verified local paper position.")
            if not c.execute("SELECT 1 FROM paper_portfolios WHERE id=?",(book,)).fetchone():
                raise ValueError("Choose a paper portfolio.")
            if c.execute("SELECT 1 FROM tickets WHERE id=?",(ref,)).fetchone():
                raise ValueError("Already submitted. Check history.")
        if not option and len(code)>15:
            raise ValueError("Invalid equity symbol.")
        q = None
        if option and not protective:
            spec=options.contract(code)
            if not any(r["symbol"]==code for r in options.listed(spec["underlying"],option_symbols=code)):
                raise ValueError("Standard contract unavailable.")
            q=options.quotes(db,[code]).get(code)
            if not q:
                raise ValueError("No option quote.")
            price=options.executable(q,side)
        elif option and protective:
            price = limit
        if not remote:
            if bracket is not None:
                raise ValueError("Webull brackets require a linked Webull paper account.")
            if not option:
                raise ValueError("Use the local stock order ticket.")
            if (price>limit if side=="BUY" else price<limit):
                raise ValueError("Limit did not cross the displayed market. No resting order was created.")
            if job and side == "BUY":
                _standing_entry_check(db, book, job)
            with transaction(db) as c:
                if linked(c, book):
                    raise ValueError("The paper venue changed before the fill.")
                row_job = _check_automation_order(c, job, book, code, option, side, qty, q, price=price)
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
                              (book,code,held,str(basis),(q or {}).get("bid") or str(price),
                               datetime.fromtimestamp(q["time"]/1000,UTC).isoformat() if q else now()))
                else:
                    c.execute("DELETE FROM contracts WHERE book=? AND code=?",(book,code))
                c.execute("UPDATE paper_accounts SET cash=? WHERE id=?",(str(cash),book))
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",(ref,book,code,side,qty,str(price),"filled",now(),job))
                if position_id and not c.execute("""UPDATE automation_positions SET exit_ref=?
                        WHERE id=? AND book=? AND code=? AND status='exiting' AND exit_ref IS NULL
                        AND json_extract(sizing,'$.exit_dispatch_ref')=?""",
                        (ref, position_id, book, code, ref)).rowcount:
                    raise ValueError("The protective position claim is unavailable.")
                if row_job and side == "SELL":
                    c.execute("""UPDATE automation_positions SET exit_ref=? WHERE status='exiting'
                                 AND id=(SELECT position FROM scanner_exit_targets WHERE job=?)""", (ref, job))
                if row_job and side == "BUY":
                    from .paper_automation import _reserve_routed_position
                    if not _reserve_routed_position(c, row_job["run_id"], job):
                        raise ValueError("A protective exit plan is required for this entry.")
                return "filled",f"{side} {qty} {code} at {price}"
        key,data=refresh(db,book)
        held=sum(D(str(x["shares"])) for x in data["position_details"] if x["symbol"]==code)
        power=min(D(data["cash"]),D(data["option_power" if option else "buying_power"]))
        matching_orders = [order for order in data.get("broker_orders", ()) if order["code"] == code
                           and order["status"] not in TERMINAL_ORDER_STATUSES]
        if remote_order_open(data,code,option) and (
                not protective or not matching_orders or any(order["side"] != "BUY" for order in matching_orders)):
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
        if option and side == "BUY" and job:
            q = options.quotes(db, [code]).get(code)
            if not q or D(str(q.get("ask") or 0)) > limit:
                raise ValueError("The current option ask does not cross the checked limit.")
        dispatch = entry_dispatch_lock(db,book) if job and side == "BUY" else nullcontext()
        with dispatch:
            if job and side == "BUY":
                _standing_entry_check(db, book, job)
            with transaction(db) as c:
                row_job = _check_automation_order(c,job,book,code,option,side,qty,q,price=limit)
                link = linked(c,book)
                if not link or link["fingerprint"]!=sha256(key.encode()).hexdigest():
                    raise ValueError("The linked paper account changed.")
                if protective:
                    previous = c.execute("""SELECT 1 FROM tickets WHERE book=? AND code=? AND side='SELL'
                        AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""",
                                         (book,code)).fetchone()
                else:
                    previous = unresolved_ticket(c,book,code)
                if previous:
                    raise ValueError("Previous Webull submission for this instrument is unresolved. Check sandbox history.")
                if row_job and side == "BUY":
                    ticker = row_job["symbol"]
                    current = json.loads(link["snapshot"])
                    for view in (data, current):
                        if any(D(str(p["shares"])) > 0 and _same_underlying(p["symbol"], ticker)
                               for p in view.get("position_details", ())) or any(
                                _same_underlying(key_code, ticker) for _, key_code in view.get("open_order_keys", ())):
                            raise ValueError("Webull paper already has exposure or an open order on this ticker.")
                c.execute("INSERT INTO tickets VALUES (?,?,?,?,?,?,?,?,?)",
                          (ref,book,code,side,qty,str(limit),"preparing",now(),job))
                if position_id and not c.execute(
                    """UPDATE automation_positions SET exit_ref=? WHERE id=? AND book=? AND code=?
                       AND status='exiting' AND exit_ref IS NULL
                       AND json_extract(sizing,'$.exit_dispatch_ref')=?""", (ref, position_id, book, code, ref)
                ).rowcount:
                    raise ValueError("The protective position claim is unavailable.")
                if row_job and side == "BUY":
                    from .paper_automation import _reserve_routed_position
                    if not _reserve_routed_position(c, row_job["run_id"], job):
                        raise ValueError("A protective exit plan is required for this entry.")
            # Advance to unconfirmed right before orders/place: preparing is provably pre-dispatch,
            # while unconfirmed retains the durable fence if dispatch outcome is unknown.
            with transaction(db) as c:
                if not c.execute("UPDATE tickets SET status='unconfirmed' WHERE id=? AND status='preparing'",
                                 (ref,)).rowcount:
                    raise ValueError("Webull ticket is no longer pending dispatch.")
            try:
                reply=sandbox("orders/place",{},body)
                status="submitted" if reply else "unconfirmed"
            except webull.WebullError as e:
                status="rejected" if e.http_status in (400,401,403,417) else "unconfirmed"
            with transaction(db) as c:
                c.execute("UPDATE tickets SET status=? WHERE id=? AND status='unconfirmed'",(status,ref))
        label = " bracket" if bracket is not None else ""
        return status,f"Webull paper · {side} {qty} {code}{label} limit {limit}. Check sandbox history."


def _standing_entry_check(db, book, job):
    from . import standing
    with transaction(db) as c:
        row = c.execute("SELECT * FROM paper_automation_jobs WHERE id=?", (job,)).fetchone()
        refusal = standing.entry_refusal(c, book, datetime.now(UTC), job=row)
    if refusal:
        raise ValueError(refusal)
