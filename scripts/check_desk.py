"""Disposable verification. Optional arguments are local holdings exports, never saved in Git."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
import os
import sys

from backend.live_feed import SYMBOL
from backend import paper, workspace as w, paper_automation as bot
from backend.lists import parse_csv
from backend.observations import record_observation
from backend.decisions import SnapshotRequest, _historical_account
from scripts import check_automation as fixture


def live_chart(db):
    import asyncio
    import base64
    from backend.decisions import get_snapshot, request_decision
    from backend.scanner import screen
    with paper.transaction(db) as conn:
        key, png = conn.execute("""SELECT c.snapshot_id,c.png FROM decision_captures c
            JOIN paper_automation_jobs j ON j.snapshot_id=c.snapshot_id
            WHERE j.status='filled' ORDER BY j.rowid LIMIT 1""").fetchone()
    snapshot = get_snapshot(db,key)
    assert snapshot["facts"]["market_data"] == "constructed"
    selected, evidence = asyncio.run(screen(snapshot))
    print("Live scanner:", selected, evidence)
    result = request_decision(db,key,image_url="data:image/png;base64,"+base64.b64encode(png).decode())
    print("Live chart:",result["status"],result["analyst"]["answers"],result["reviewer"]["answers"])
    assert selected and result["analyst"]["call"] == result["reviewer"]["call"] == "returned"
    assert not result["eligible_for_paper_order"]


def imports(db, data):
    parsed = parse_csv(data, True)
    settings = w.PortfolioCreate(name="Imported", holdings_csv=data, starting_cash=parsed["cash"])
    book = w.create_portfolio(db, w.DEFAULT_PROFILE_ID, settings, starting_cash=settings.starting_cash)["id"]
    result = next(p for p in w.workspace(db)["portfolios"] if p["id"] == book)
    gain = sum(r["gain"] for r in parsed["rows"])
    assert len(result["positions"]) == len(parsed["rows"])
    assert Decimal(result["opening_gain"]) == gain
    assert abs(Decimal(result["gain_loss"]) - gain) < Decimal(".001")
    assert not paper.paper_state(db, book, SYMBOL)["orders"]
    with paper.transaction(db) as conn:
        for row in parsed["rows"]:
            account = _historical_account(conn, row["symbol"], book, paper.stamp(datetime.now(UTC)), 0, 0)
            assert account["shares"] == row["shares"]
    print("PASS import, opening P/L, decision positions and no invented fills:", len(parsed["rows"]), "symbols")


def deletion(db):
    owner = w.DEFAULT_PROFILE_ID
    w.initialize_workspace(db)
    settings = w.PortfolioCreate(name="Temporary", holdings_csv="Symbol,Quantity,Price,Value $,Gain/Loss $\nSPY,2,50,100,10")
    book = w.create_portfolio(db, owner, settings, starting_cash=0)["id"]
    result = next(p for p in w.workspace(db)["portfolios"] if p["id"] == book)
    assert result["since_import"] and result["day_change_percent"] == 0
    with paper.transaction(db) as conn:
        conn.execute("INSERT INTO watchlists VALUES (?,?,?,?,?)", ("test",owner,"Keep",book,"[]"))
    run = bot.start_automation(db,bot.AutomationStart(book=book,mode="sma"))["run"]["id"]
    for profile, target in [(owner,book), (owner,"live"), (str(uuid4()),book)]:
        try:
            w.delete_portfolio(db,profile,target)
        except (ValueError,LookupError):
            continue
        raise AssertionError("Unsafe deletion accepted")
    bot.stop_automation(db,run)
    assert w.delete_portfolio(db,owner,book)["selected"] == "live"
    with paper.transaction(db) as conn:
        assert conn.execute("SELECT tag FROM watchlists WHERE id='test'").fetchone()[0] is None
        assert not conn.execute("SELECT 1 FROM paper_accounts WHERE id=?", (book,)).fetchone()
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    print("PASS import baseline, protected deletion, watchlist retention and ledger integrity")


def ownership(db):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from backend.lists import save, lists, ListEdit
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(feed=SimpleNamespace(db_path=db))))
    owner = w.DEFAULT_PROFILE_ID
    other = w.create_profile(db,w.ProfileSettings(name="Other"))["id"]
    draft = ListEdit(name="Stocks",symbols=["SPY"])
    key = save(owner,draft,request)["id"]
    assert lists(owner,request)[0]["tag"] is None and not lists(other,request)
    draft.id, draft.tag = key, "live"
    save(owner,draft,request)
    assert lists(owner,request)[0]["tag"] == "live"
    for candidate in (draft,ListEdit(name="Wrong tag",symbols=["SPY"],tag="live")):
        try:
            save(other,candidate,request)
        except HTTPException as exc:
            assert exc.status_code in (404,409)
        else:
            raise AssertionError("Cross-profile edit accepted")
    count=len(w.workspace(db)["portfolios"])
    try:
        w.create_portfolio(db,owner,w.PortfolioCreate(name="Invalid",holdings_csv="Symbol,Quantity\\nSPY,-1"))
    except ValueError:
        pass
    assert len(w.workspace(db)["portfolios"])==count
    print("PASS account isolation, optional tag, foreign tag rejection and invalid import rollback")


def manual(db):
    def submit(side, kind, price, request=None):
        return paper.execute_action(db, "live", "SPY", side, request or str(uuid4()), 1,
                                    order_type=kind, trigger_price=price)
    def tick(price):
        nonlocal time
        time += timedelta(seconds=1)
        record_observation(db, dict(id="SPY", time=int(time.timestamp()*1000), price=price, test_data=True), time)
        paper.process_live_account(db)
        return paper.paper_state(db,"live","SPY")["orders"][0]
    time = datetime.now(UTC)
    for side,kind,miss,hit in [('buy','limit',101,100),('sell','limit',99,102),
                                ('buy','stop',99,103),('sell','stop',101,95)]:
        key = str(uuid4())
        order = submit(side,kind,100,key)
        assert submit(side,kind,100,key)["id"] == order["id"]
        assert tick(miss)["status"] == "pending"
        filled = tick(hit)
        assert filled["status"] == "filled" and Decimal(filled["price"]) == hit
    order = submit("buy","limit",80)
    paper.cancel_manual(db,"live",order["id"])
    assert tick(70)["status"] == "cancelled"
    for bad in (0,-1,"NaN",None):
        try:
            submit("buy","stop",bad)
        except ValueError:
            continue
        raise AssertionError("Accepted invalid trigger")
    print("PASS buy/sell limits and stops, equality, gaps, retries, cancellation and invalid triggers")


def replay(db):
    fixture.seed(db)
    fixture.save(db,fixture.SYMBOL,"14:37:05",5)
    fixture.save(db,fixture.SYMBOL,"14:37:15",6)
    frame = None
    for _ in range(5):
        frame = fixture.next_frame(db,frame)
    book = str(uuid4())
    run = bot.start_automation(db,bot.AutomationStart(mode="sma",**fixture.selection(book,frame)))["run"]["id"]
    frame = fixture.advance(db,book,frame)
    assert fixture.claim(db,run,book,frame,"14:34:00")["status"] == "pending"
    assert fixture.claim(db,run,book,frame,"14:34:00")["status"] == "already_handled"
    frame = fixture.advance(db,book,frame)
    assert bot.automation_state(db,run)["account"]["shares"] == 1
    frame = fixture.advance(db,book,frame)
    assert fixture.claim(db,run,book,frame,"14:35:00")["status"] == "no_order"
    frame = fixture.advance(db,book,frame)
    frame = fixture.advance(db,book,frame)
    assert fixture.claim(db,run,book,frame,"14:36:00")["status"] == "pending"
    frame = fixture.advance(db,book,frame)
    assert bot.automation_state(db,run)["account"]["shares"] == 0
    print("PASS SMA crossover buy and sell, duplicate suppression, no provider calls")


def level1(price, when):
    ms = int(when.timestamp()*1000)
    return dict(id=SYMBOL, time=ms, price=price, last=price, bid=round(price*0.9999, 4), ask=round(price*1.0001, 4),
                bid_size=100, ask_size=100, quote_time_ms=ms, recv_ts_ms=ms)


def indicator_run(db, mode):
    from backend.indicators import trading_signal
    assert not trading_signal(mode,[100],2,3)["ready"]
    class Clock(datetime):
        current = fixture.at("14:30:00")
        @classmethod
        def now(cls,tz=None):
            return cls.current
    w.initialize_workspace(db)
    with patch.object(bot,"datetime",Clock), patch.object(paper,"datetime",Clock):
        run = bot.start_automation(db,bot.AutomationStart(mode=mode))["run"]["id"]
        start = Clock.current
        for i,price in enumerate([100]*35+[99,120,50,50,50]):
            candle = start + timedelta(minutes=i)
            Clock.current = candle + timedelta(seconds=5)
            record_observation(db,level1(price,Clock.current),Clock.current)
            paper.process_live_account(db)
            if i < 35:
                continue
            Clock.current = candle + timedelta(minutes=1,seconds=1)
            # Entries pass the Level 1 gate only on a fresh two-sided quote, so quote again at claim time.
            record_observation(db,level1(price,Clock.current),Clock.current)
            req = SnapshotRequest(symbol=SYMBOL,timestamp=candle)
            bot.claim_candle(db,run,req,"Fixture")
            assert bot.claim_candle(db,run,req,"Fixture")["status"] == "already_handled"
        orders = paper.paper_state(db,"live",SYMBOL)["orders"]
        assert len(orders)==2 and all(o["origin"]==mode.upper() and o["status"]=="filled" for o in orders), orders
        state = bot.automation_state(db,run)
        assert state["account"]["shares"]==0
        assert {j["crossover"] for j in state["jobs"] if j["status"]=="filled"}=={"up","down"}
        assert all(j["explanation"] for j in state["jobs"])
        print("PASS",mode,"warm-up, buy, sell, duplicate suppression, evidence and order source")


def multi(db, ai=False):
    # Simulate the live clock and market only in this disposable database.
    class Clock(datetime):
        current = fixture.at("14:34:30")
        @classmethod
        def now(cls,tz=None):
            return cls.current
    def tick(symbol,time,price):
        instant = fixture.at(time)
        record_observation(db,dict(level1(price,instant),id=symbol),instant)
    w.initialize_workspace(db)
    with patch.object(bot,"datetime",Clock), patch.object(paper,"datetime",Clock):
        run = bot.start_automation(db,bot.AutomationStart(mode="openai" if ai else "sma",symbol="SPY",symbols=["SPY","MSFT"]))["run"]["id"]
        assert w.workspace(db)["portfolios"][0]["automated_symbols"] == ["MSFT","SPY"]
        for symbol in ("SPY","MSFT"):
            for minute,price in enumerate([13,10,7,13,19],30):
                tick(symbol,f"14:{minute}:05",price)
        Clock.current=fixture.at("14:35:06")
        for symbol in ("SPY","MSFT"):
            tick(symbol,"14:35:06",19)  # fresh two-sided quote for the Level 1 entry gate
        if ai:
            check_risk_chat(db)
        sized={}
        for symbol in ("SPY","MSFT"):
            job=bot.claim_candle(db,run,SnapshotRequest(symbol=symbol,timestamp=fixture.at("14:34:00")),"Fixture")
            if ai:
                facts = job["snapshot"]["facts"]
                sizing = facts["sizing"]
                assert facts["risk_level"] == "aggressive" and facts["risk_pct"] == 0.015, facts
                assert sizing["quantity"] >= 1 and sizing["risk_pct"] == 0.015, sizing
                assert Decimal(sizing["dollars_at_risk"]) <= Decimal(sizing["equity"]) * Decimal("0.015"), sizing
                sized[symbol] = sizing["quantity"]
                job = fixture.analyze(db,run,job,controlled_decision)
            assert job["status"]=="pending",job
            tick(symbol,"14:35:15",10)
        Clock.current=fixture.at("14:35:16")
        paper.process_live_account(db)
        held={}
        for symbol in ("SPY","MSFT"):
            state=paper.paper_state(db,"live",symbol)
            held[symbol]=state["account"]["shares"]
            # Risk-based sizing: never a fixed count. AI buys fill the Python-sized quantity.
            assert held[symbol]>=1 and held[symbol]==sized.get(symbol,held[symbol]), (held, sized)
            assert all(o["origin"]==("OpenAI" if ai else "SMA") for o in state["orders"])
        # Both symbols filled at $10 from the shared $1,000 cash.
        assert Decimal(state["account"]["cash"])==1000-10*sum(held.values()), (state["account"], held)
        bot.stop_automation(db,run)
        assert not w.workspace(db)["portfolios"][0]["automated_symbols"]
    print("PASS", "controlled AI" if ai else "SMA", "two symbols, separate fills, shared cash, order origins and Stop")


def controlled_decision(db, snapshot_id, **kwargs):
    from backend.decisions import request_decision
    def reply(snapshot, questions, image, context):
        assert snapshot["facts"]["risk_level"] == "aggressive"
        answers = {"verdict":"accept"} if context else {"action":"buy","crossover":"up","evidence":"sufficient"}
        return {"id":"fixture","answers":[dict(name=k,type="choice",choice=v) for k,v in answers.items()]}
    return request_decision(db,snapshot_id,ask=reply,provider="Controlled fixture",**kwargs)


def check_risk_chat(db):
    import asyncio
    from backend.chart_agent import ChartAgentRequest, run_chart_agent
    from backend.decisions import create_snapshot, _validate
    from backend.risk import apply_policy, risk_level
    selection = SnapshotRequest(symbol="SPY",timestamp=fixture.at("14:34:00"))
    saved = create_snapshot(db,selection,"Fixture")
    chart = dict(snapshot_id=saved["id"], image_url=fixture.fixture_png(saved["id"]))
    def ask(question, attachment=chart):
        request = ChartAgentRequest(question=question,chart=attachment,
                                    history=[dict(role="assistant",content="/risk aggressive")])
        return asyncio.run(run_chart_agent(db,request))
    assert ask("/risk")["tools"]["paper_risk"]["level"] == "balanced"
    assert ask("/risk aggressive",None)["error"] and ask("/risk unlimited")["error"]
    assert ask("/risk conservative")["tools"]["paper_risk"]["level"] == "conservative"
    facts = saved["facts"]
    facts["account"]["shares"] = 1
    apply_policy(facts,"conservative")
    assert _validate("buy",facts)[0] is None
    assert ask("Set risk to aggressive.")["tools"]["paper_risk"]["level"] == "aggressive"
    assert ask("/risk")["tools"]["paper_risk"]["level"] == "aggressive"
    apply_policy(facts,"aggressive")
    facts["account"]["cash"] = "1"
    assert _validate("buy",facts)[0] is None
    with paper.transaction(db) as conn:
        assert risk_level(conn,"other") == "balanced"
    print("PASS scoped chat risk, invalid commands, history isolation, conservative and cash checks")


if __name__ == "__main__":
    with TemporaryDirectory() as folder, patch.dict(os.environ,INVEST_PAPER_TEST_MODE="1"):
        root=Path(folder)
        deletion(root/"delete.sqlite")
        for mode in ("ema","rsi","macd"):
            indicator_run(root/(mode+".sqlite"),mode)
        db=root/"imports.sqlite"
        w.initialize_workspace(db)
        imports(db,"Symbol,Quantity,Price,Value $,Gain/Loss $\nSPY,2,50,100,10")
        for path in sys.argv[1:]:
            imports(db,Path(path).read_text(encoding="utf-8-sig"))
        ownership(db)
        manual(db)
        replay(root/"replay.sqlite")
        multi(root/"multi.sqlite")
        multi(root/"risk.sqlite",ai=True)
