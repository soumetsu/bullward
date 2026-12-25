"""Close only remaining local OpenAI quantities. Sales consume AI inventory first."""
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4
from . import order_hours, paper, paper_automation, venues


def plan(c,book):
    if venues.linked(c,book) or not c.execute("SELECT 1 FROM paper_portfolios WHERE id=?",(book,)).fetchone():
        raise ValueError("Bulk close requires a local portfolio with complete fill history.")
    counts={}
    def add(code,side,n,ai):
        prior=counts.get(code,0)
        counts[code]=max(0,prior-n) if side.lower()=="sell" else prior+(n if ai else 0)

    # Replay in the order the fills were recorded: the clock can step back, and a sale counted before its buy would
    # leave shares marked as AI-owned that belong to the owner.
    if venues.exists(c,"run_symbols"):
        for r in c.execute("""SELECT o.symbol,o.side,o.quantity,j.id IS NOT NULL AND coalesce(s.mode,'openai')='openai'
            FROM paper_orders o JOIN paper_fills f ON f.order_id=o.id
            LEFT JOIN paper_automation_jobs j ON j.order_id=o.id
            LEFT JOIN run_symbols s ON s.run=j.run_id AND s.ticker=j.symbol
            LEFT JOIN paper_pnl p ON p.account_id=o.account_id AND p.event='Fill' AND p.event_key=CAST(o.id AS TEXT)
            WHERE o.account_id=? ORDER BY +p.id,o.id""",(book,)):
            add(*r)
    contracts={}
    if venues.exists(c,"tickets"):
        for r in c.execute("""SELECT code,side,qty,job IS NOT NULL FROM tickets
            WHERE book=? AND status='filled' ORDER BY rowid""",(book,)):
            add(*r)
        contracts=dict(c.execute("SELECT code,qty FROM contracts WHERE book=?",(book,)))
    orders=[]
    for code,n in sorted(counts.items()):
        if not n:
            continue
        option=code in contracts
        held=contracts[code] if option else paper.position(c,book,code)["shares"]
        if held:
            orders.append(dict(code=code,qty=min(n,held),option=option))
    return orders


def preview(db,book):
    with paper.transaction(db) as c:
        return plan(c,book)


def close(db,book,expected):
    results=[]
    with venues.lock:
        with paper.transaction(db) as c:
            actual=plan(c,book)
            if not actual or actual!=expected:
                raise ValueError("Positions changed. Review again.")
            expected=actual
            for run, in c.execute("SELECT id FROM paper_automation_runs WHERE book=? AND enabled=1",(book,)).fetchall():
                paper_automation._stop(c,run,"Stopped for AI liquidation.")
            for item in expected:
                if item["option"]:
                    continue
                code=item["code"]
                if c.execute("SELECT 1 FROM paper_orders WHERE account_id=? AND symbol=? AND side='sell' AND status='pending'",(book,code)).fetchone():
                    results.append(code+" skipped (pending sale)")
                    continue
                order=paper.submit_order(c,book,code,"sell",uuid4().hex,item["qty"],None)
                waits=order["status"]=="pending" and not order_hours.trades(order_hours.REGULAR,datetime.now(UTC))
                results.append(code+" "+order["status"]+(" (sells at the next regular open)" if waits else ""))
        for item in expected:
            if item["option"]:
                code=item["code"]
                try:
                    _,detail=venues.submit(db,book,code,True,"SELL",item["qty"],Decimal("0.0001"),uuid4().hex)
                except ValueError as exc:
                    detail=f"{code} skipped ({exc})"
                except Exception:
                    detail=code+" unconfirmed. Check history."
                results.append(detail)
    return results
