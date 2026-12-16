"""Standard US contracts, with observed IV samples only."""
from datetime import datetime, UTC, date, timedelta
from decimal import Decimal
import re
import time
from . import webull
from .paper import transaction
from .timeframes import EASTERN

CONTRACTS = "/trading/instruments/options/contracts/list"
QUOTES = "/market-data/options/snapshots/list"
_cache = {}


def today():
    return datetime.now(EASTERN).date()


def contract(code):
    m = re.fullmatch(r"([A-Z.]{1,6})(\d{6})([CP])(\d{8})", code)
    if not m:
        raise ValueError("Choose a standard US contract.")
    root, expiry, side, strike = m.groups()
    return dict(symbol=code, underlying=root, expiry=datetime.strptime(expiry,"%y%m%d").date().isoformat(),
                kind="CALL" if side=="C" else "PUT", strike=float(Decimal(strike)/1000))


def listed(symbol, **filters):
    params = dict(category="US_OPTION", underlying_symbols=symbol, **filters)
    key = tuple(sorted(params.items()))
    if key in _cache and time.monotonic()-_cache[key][0] < 300:
        return _cache[key][1]
    rows = []
    for _ in range(6):
        page = webull._market_request(CONTRACTS,params,paper=True)
        for item in page.get("data",[]):
            if (item.get("root_symbol")==symbol and item.get("def_type")=="STANDARD"
                    and Decimal(item["multiplier"])==100 and item.get("status")=="LISTING"):
                rows.append(contract(item["symbol"]))
        if not page.get("pagination_key"):
            break
        params["pagination_key"]=page["pagination_key"]
    if len(_cache)>100:
        _cache.clear()
    _cache[key]=(time.monotonic(),rows)
    return rows


def quotes(db, codes):
    rows = {}
    for start in range(0,len(codes),20):
        group=codes[start:start+20]
        params=dict(category="US_OPTION",symbols=",".join(group))
        try:
            data=webull._market_request(QUOTES,params)
            source="Webull"
        except webull.WebullError:
            data=webull._market_request(QUOTES,params,paper=True)
            source="Webull sandbox"
        received=int(time.time()*1000)
        with transaction(db) as c:
            for q in data:
                code=q["symbol"]
                if code not in group:
                    continue
                t=int(q.get("quote_time") or 0)
                if t and q.get("imp_vol") is not None:
                    c.execute("INSERT OR REPLACE INTO option_iv VALUES (?,?,?)",(code,t,float(q["imp_vol"])))
                    c.execute("DELETE FROM option_iv WHERE code=? AND t NOT IN (SELECT t FROM option_iv WHERE code=? ORDER BY t DESC LIMIT 48)",(code,code))
                history=[r[0] for r in c.execute("SELECT iv FROM option_iv WHERE code=? ORDER BY t",(code,))]
                rows[code]=dict(contract(code),source=source,history=history,time=t,delay=q.get("delay_minutes"),
                    **{k:q.get(k) for k in ("ask","bid","price","change","delta","volume","open_interest","imp_vol")},
                    **level1(q,t,received))
    return rows


def _first(q,*names):
    return next((q[n] for n in names if q.get(n) is not None),None)


def level1(q,t,received):
    """Level 1 fields the Tier 1 gates read (bid/ask sizes, last trade, quote and receipt times)."""
    return dict(bid_size=_first(q,"bid_size","bid_volume","bid_qty"),ask_size=_first(q,"ask_size","ask_volume","ask_qty"),
                last=_first(q,"last","last_price","price"),quote_time_ms=t or None,recv_ts_ms=received)


def chain(db,symbol,expiry=None,count=10,center=None):
    snap=webull.snapshot(symbol)
    spot,spot_time=snap["price"],snap.get("time")
    width=max(5,spot*.025)
    near=listed(symbol,strike_price_gte=str(max(0,int(spot-width))),strike_price_lte=str(int(spot+width)),
                start_date=today().isoformat(),end_date=(today()+timedelta(days=90)).isoformat())
    dates=sorted({r["expiry"] for r in near if r["expiry"]>=today().isoformat()})
    expiry=expiry or next((d for d in dates if d>today().isoformat()),next(iter(dates),None))
    if not expiry:
        raise ValueError("No nearby expirations. Choose an exact expiry date.")
    rows=listed(symbol,start_date=expiry,end_date=expiry)
    strikes=sorted({r["strike"] for r in rows if r["expiry"]==expiry},key=lambda v:abs(v-(center or spot)))[:count]
    selected=[r for r in rows if r["expiry"]==expiry and r["strike"] in strikes]
    data=quotes(db,[r["symbol"] for r in selected])
    return dict(spot=spot,spot_time=spot_time,dates=dates,expiry=expiry,contracts=[data.get(r["symbol"],r) for r in selected])


def record_iv(db,rows):
    """Store observed IV samples (same table and 48-sample cap as quotes()) and attach history."""
    with transaction(db) as c:
        for row in rows:
            code,t,iv=row["symbol"],row.get("time") or 0,row.get("imp_vol")
            if t and iv is not None:
                c.execute("INSERT OR REPLACE INTO option_iv VALUES (?,?,?)",(code,t,float(iv)))
                c.execute("DELETE FROM option_iv WHERE code=? AND t NOT IN (SELECT t FROM option_iv WHERE code=? ORDER BY t DESC LIMIT 48)",(code,code))
            row["history"]=[r[0] for r in c.execute("SELECT iv FROM option_iv WHERE code=? ORDER BY t",(code,))]
    return rows


async def schwab_chain(db,symbol,expiry=None,count=10,center=None,client=None):
    """Additive Schwab source (real-time OPRA with Greeks). Same shape as chain(); read-only."""
    from starlette.concurrency import run_in_threadpool
    from . import schwab
    data=await (client or schwab.get_client()).chain(symbol,expiry,count,center,today=today())
    await run_in_threadpool(record_iv,db,data["contracts"])
    return data


def executable(q,side):
    now=datetime.now(EASTERN)
    if q["expiry"]<now.date().isoformat() or (q["expiry"]==now.date().isoformat() and now.hour>=16):
        raise ValueError("Expired contract.")
    age=time.time()-q.get("time",0)/1000
    if not -30<=age<=180+60*int(q.get("delay") or 0):
        raise ValueError("Missing or stale option quote.")
    price=Decimal(str(q.get("ask" if side=="BUY" else "bid") or 0))
    if not price.is_finite() or price<=0:
        raise ValueError("No executable option price.")
    return price
