"""Offline integration tests. All HTTP calls are replaced before creating a run."""
from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from uuid import uuid4

from backend import decisions, option_chain, option_strategy, venues, workspace, webull
from backend import paper_automation as bot
from backend.observations import record_observation
from scripts import check_automation as fixture


def stamp():
    # Quotes are stamped on the fixture clock; option_chain's wall clock is patched to the same clock below.
    return int((Clock.current or datetime.now(UTC)).timestamp()*1000)


# One $1 contract risks (35% stop + slippage) x 100 = about $40: inside a 5% budget on $1,000 (the most a run
# may override), so risk-based sizing buys exactly one contract.
FIXTURE_RISK = {"risk_pct": 0.05}


def level1(price, instant):
    ms=int(instant.timestamp()*1000)
    return dict(id="SPY",time=ms,price=price,last=price,bid=round(price*0.9999,4),ask=round(price*1.0001,4),
                bid_size=100,ask_size=100,quote_time_ms=ms,recv_ts_ms=ms)


class FixtureTime:
    @staticmethod
    def time():
        return Clock.current.timestamp() if Clock.current else time.time()


def quote(kind="C",delay=0,ask="1",bid="0.95"):
    code="SPY391216"+kind+"00019000"
    return dict(option_chain.contract(code),ask=ask,bid=bid,time=stamp(),delay=delay,bid_size=20,ask_size=20,
                history=[.2,.21],imp_vol=.21,volume=1200,open_interest=2500,delta=.5,price=float(ask),change=.05)


def browser_chain(*args,delay=0,ask="1",bid="0.95",**kwargs):
    expiry=(args[2] if len(args)>2 else kwargs.get("expiry")) or "2039-12-16"
    return dict(spot=19,spot_time=stamp(),dates=["2039-12-16","2039-12-23"],expiry=expiry,
                contracts=[dict(quote(k,delay,ask,bid),expiry=expiry) for k in ("C","P")])


def delayed_browser_chain(*args,**kwargs):
    """The SmokeTest's chain: 15-minute delayed $2 quotes, so the UI must label the delay."""
    return browser_chain(*args,delay=15,ask="2",bid="1.9",**kwargs)


class Clock(datetime):
    current=None
    @classmethod
    def now(cls,tz=None):
        return cls.current


def decide(db,snapshot_id,choice="buy",**kwargs):
    def reply(snapshot,questions,image,context):
        answers={"verdict":"accept"} if context else {"action":choice,"crossover":"up","evidence":"sufficient"}
        return {"id":"fixture","answers":[dict(name=k,type="choice",choice=v) for k,v in answers.items()]}
    return decisions.request_decision(db,snapshot_id,ask=reply,provider="Controlled",**kwargs)


def run(db,remote,options,mixed=None):
    sent=[]
    confirmed=False
    def transport(path,params,body=None,*,paper=False):
        assert paper
        if path.endswith("accounts/list"):
            return [dict(account_class="INDIVIDUAL_CASH",account_id="fixture")]
        if path.endswith("balances/get"):
            return dict(account_currency_assets=[dict(currency="USD",cash_balance="1000",buying_power="1000",
                option_buying_power="1000",net_liquidation_value="1000",day_profit_loss="0",unrealized_profit_loss="0")])
        if path.endswith("positions/list"):
            return []
        if path.endswith("orders/list"):
            return {"data":[]}
        if path.endswith("orders/get"):
            if not confirmed:
                raise webull.WebullError("unavailable")
            return dict(client_order_id=params["client_order_id"],orders=[dict(symbol="SPY",side="BUY",
                        total_quantity="1",filled_price="19",place_time_at=venues.now(),status="FILLED")])
        if path.endswith("preview"):
            return {"estimated_cost":"200"}
        assert path=="/trading/orders/place"
        sent.append(json.loads(body)["new_orders"][0])
        if options:
            raise webull.WebullError("unavailable")
        return {"accepted":True}

    with patch.object(webull,"_market_request",transport),patch.object(bot,"datetime",Clock),patch.object(venues,"datetime",Clock), \
         patch.object(option_chain,"datetime",Clock),patch.object(option_chain,"time",FixtureTime), \
         patch.object(option_chain,"chain",browser_chain),patch.object(option_chain,"listed",side_effect=lambda *a,**k:[quote()]), \
         patch.object(option_chain,"quotes",side_effect=lambda *a,**k:{quote()["symbol"]:quote()}):
        workspace.initialize_workspace(db)
        book=venues.link(db,workspace.DEFAULT_PROFILE_ID) if remote else "live"
        Clock.current=fixture.at("14:34:30")
        run_id=bot.start_automation(db,bot.AutomationStart(book=book,mode="openai",symbol="SPY",options=options,mixed=bool(mixed),webull_paper=remote,
                                               risk_overrides=FIXTURE_RISK))["run"]["id"]
        for minute,price in enumerate([13,10,7,13,19],30):
            instant=fixture.at(f"14:{minute}:05")
            record_observation(db,level1(price,instant),instant)
        Clock.current=fixture.at("14:35:06")
        record_observation(db,level1(19,Clock.current),Clock.current)  # fresh quote for the Level 1 entry gate
        request=decisions.SnapshotRequest(symbol="SPY",book=book,timestamp=fixture.at("14:34:00"))
        job=bot.claim_candle(db,run_id,request,"Fixture")
        facts=job["snapshot"]["facts"]
        facts.setdefault("risk_pct",FIXTURE_RISK["risk_pct"])  # direct candidate() calls below skip run settings
        assert Decimal(facts["account"]["value"])==1000
        if options:
            assert facts["option_plan"].get("action")=="buy", facts["option_plan"]
            assert decisions._validate("sell",facts)[1]
            facts["sma"]["crossover"]="down"
            assert option_strategy.candidate(db,facts,Clock.current)["quote"]["kind"]=="PUT"
        if mixed:
            result=fixture.analyze(db,run_id,job,lambda *a,**kw:decide(*a,choice=mixed,**kw))
            assert result["status"]==("filled" if mixed=="option" else "pending"),result
            for minute,price in [(35,20),(36,21),(37,22),(38,23)]:
                instant=fixture.at(f"14:{minute}:05")
                record_observation(db,level1(price,instant),instant)
            Clock.current=fixture.at("14:38:01")
            resumed=bot.start_automation(db,bot.AutomationStart(book=book,mode="openai",symbol="SPY",options=True,mixed=True,
                                                                  risk_overrides=FIXTURE_RISK))["run"]["id"]
            with bot._reader(db) as c:
                assert bot.run_handoff.settings(c,book)["mixed"]
            Clock.current=fixture.at("14:39:04")
            request.timestamp=fixture.at("14:36:00")
            assert bot.claim_candle(db,resumed,request,"Fixture")["status"]=="outside_run"
            request.timestamp=fixture.at("14:38:00")
            next_job=bot.claim_candle(db,resumed,request,"Fixture")
            handoff=next_job["snapshot"]["facts"]["handoff"]
            assert handoff["observed_minutes"]==3 and handoff["last_price"]==22,handoff
            fixture.analyze(db,resumed,next_job,decide)
            assert bot.automation_state(db,resumed)["jobs"][0]["handoff"]==handoff
            print("PASS mixed",mixed,"and restart gap")
            return
        result=fixture.analyze(db,run_id,job,decide)
        assert bot.claim_candle(db,run_id,request,"Fixture")["status"]=="already_handled"
        if remote:
            assert result["status"]==("unconfirmed" if options else "submitted"),result
            assert len(sent)==1 and sent[0]["instrument_type"]==("OPTION" if options else "EQUITY")
            try:
                # The fence is per instrument: retry the same one while its submission is unconfirmed.
                code=quote()["symbol"] if options else "SPY"
                venues.submit(db,book,code,options,"BUY",1,Decimal("1") if options else Decimal("19"),uuid4().hex)
            except ValueError as e:
                assert "unresolved" in str(e)
            else:
                raise AssertionError("Unconfirmed submission allowed another order")
            assert len(sent)==1
            confirmed=True
            venues.refresh(db,book)
            assert bot.automation_state(db,run_id)["jobs"][0]["status"]=="filled"
            if options:
                assert sent[0]["legs"][0]["option_type"]=="CALL"
        else:
            assert result["status"]=="filled" and not sent,result
            a=option_strategy.account(db,book,"SPY")
            assert Decimal(a["cash"])==900 and Decimal(a["value"])==995, a
            summary=next(p for p in workspace.workspace(db)["portfolios"] if p["id"]==book)
            assert summary["tickets"][0]["automated"]
            assert Decimal(summary["day_change"])==-5 and summary["day_change_percent"]==-0.5, summary
            facts["account"]=a
            assert option_strategy.candidate(db,facts,Clock.current)["action"]=="sell"
            def sell():
                venues.submit(db,book,quote()["symbol"],True,"SELL",1,Decimal("0.95"),uuid4().hex)
            from backend import liquidation
            with venues.transaction(db) as c:
                assert venues.option_baseline(c,book,"2040-01-01")==-5
                c.execute("DELETE FROM option_marks")
                assert venues.option_baseline(c,book,"2040-01-01") is None
            orders=liquidation.preview(db,book)
            assert orders==[dict(code=quote()["symbol"],qty=1,option=True)]
            try:
                liquidation.close(db,book,[])
            except ValueError:
                pass
            else:
                raise AssertionError("Empty confirmation accepted")
            assert bot.automation_state(db,run_id)["run"]["enabled"]
            assert "SELL" in liquidation.close(db,book,orders)[0]
            assert not liquidation.preview(db,book)
            with venues.transaction(db) as c:
                assert venues.option_baseline(c,book,"2040-01-01")==-5
            assert not bot.automation_state(db,run_id)["run"]["enabled"]
            try:
                sell()
            except ValueError:
                pass
            else:
                raise AssertionError("Oversell accepted")
            assert Decimal(option_strategy.account(db,book,"SPY")["cash"])==995
        print("PASS", "mock sandbox" if remote else "local", "options" if options else "shares")


if __name__=="__main__":
    for choice in ("option","buy"):
        with TemporaryDirectory() as folder:
            run(Path(folder)/"test.sqlite",False,True,choice)
    for remote,options in [(False,True),(True,True),(True,False)]:
        with TemporaryDirectory() as folder:
            run(Path(folder)/"test.sqlite",remote,options)
