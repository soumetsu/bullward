"""Standard US contracts, with observed IV samples only.

Schwab real-time chains and quotes (Greeks, IV, OI, volume, sizes, quote ages) are the default source; Webull
serves when Schwab is unconfigured, unauthorized, expired, rate-limited or failing (data_source.Resolver), and
every response states which source served it, why it fell back, and the quote age.
"""
import asyncio
import logging
import sqlite3
from datetime import datetime, UTC, date, timedelta
from decimal import Decimal
import re
import time
from . import data_source, webull
from .paper import transaction
from .timeframes import EASTERN

CONTRACTS = "/trading/instruments/options/contracts/list"
QUOTES = "/market-data/options/snapshots/list"
_cache = {}
SANDBOX = "Webull sandbox"
SANDBOX_DELAY_MINUTES = 15   # the Webull sandbox serves 15-minute delayed quotes
log = logging.getLogger(__name__)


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


def _webull_quotes(db, codes):
    rows = {}
    for start in range(0,len(codes),20):
        group=codes[start:start+20]
        params=dict(category="US_OPTION",symbols=",".join(group))
        try:
            data=webull._market_request(QUOTES,params)
            source="Webull"
        except webull.WebullError:
            data=webull._market_request(QUOTES,params,paper=True)
            source=SANDBOX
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
                delay=q.get("delay_minutes")
                if delay is None and source==SANDBOX:
                    delay=SANDBOX_DELAY_MINUTES
                rows[code]=dict(contract(code),source=source,history=history,time=t,delay=delay,
                    delayed=bool(delay) or source==SANDBOX,
                    **{k:q.get(k) for k in ("ask","bid","price","change","delta","volume","open_interest","imp_vol")},
                    **level1(q,t,received))
    return rows


def _first(q,*names):
    return next((q[n] for n in names if q.get(n) is not None),None)


def level1(q,t,received):
    """Level 1 fields the Tier 1 gates read (bid/ask sizes, last trade, quote and receipt times)."""
    return dict(bid_size=_first(q,"bid_size","bid_volume","bid_qty"),ask_size=_first(q,"ask_size","ask_volume","ask_qty"),
                last=_first(q,"last","last_price","price"),quote_time_ms=t or None,recv_ts_ms=received,
                quote_age_ms=(received-t) if t else None)


def schwab_row(code,q):
    """schwab.normalize_quote() output -> the quotes() row shape (contract fields, time/delay for executable())."""
    delayed=bool(q.get("delayed"))
    last=q.get("last")
    return dict(contract(code),source="Schwab",history=[],time=q.get("quote_time_ms") or 0,delay=15 if delayed else 0,
                delayed=delayed,price=last if last is not None else q.get("mark"),mark=q.get("mark"),change=None,
                **{k:q.get(k) for k in ("ask","bid","delta","gamma","theta","vega","rho","volume","open_interest",
                                         "imp_vol","bid_size","ask_size","last","quote_time_ms","trade_time_ms",
                                         "recv_ts_ms","quote_age_ms")})


async def schwab_quotes(codes,client=None):
    """Real-time Schwab option quotes keyed by repo option code (read-only; no database)."""
    from . import schwab
    raw=await (client or schwab.get_client()).quotes(list(codes))
    return {code:schwab_row(code,raw[code]) for code in codes if code in raw}


def quotes(db, codes, *, source=None):
    """Option quotes for Tier 1 callers (exit engine, strategies, venues). Schwab first via the app loop bridge;
    Webull for any code Schwab did not return, or for everything when Schwab cannot serve."""
    resolver=data_source.get_resolver()
    choice=resolver.choose(source)
    rows={}
    if choice.source==data_source.SCHWAB:
        try:
            rows=resolver.run_sync(lambda: schwab_quotes(codes))
        except Exception as error:
            if choice.strict:
                raise
            choice=choice.fallback(resolver.note_failure(error))
        else:
            if rows:
                resolver.note_success()
            _record_iv_locally(db,list(rows.values()))
    missing=[c for c in codes if c not in rows]
    if missing and not (choice.strict and choice.source==data_source.SCHWAB):
        fallback=_webull_quotes(db,missing)
        # Schwab served but omitted these codes: say so instead of passing Webull rows off as unexplained.
        reason=choice.reason or ("missing" if choice.source==data_source.SCHWAB else None)
        if reason:
            for row in fallback.values():
                row["fallback_reason"]=reason
        rows.update(fallback)
    return rows


def describe(data,choice):
    """Attach which source served a chain, why it fell back, and how old its quotes are."""
    contracts=data.get("contracts") or []
    sandbox=any(isinstance(c,dict) and c.get("source")==SANDBOX for c in contracts)
    label="Schwab" if choice.source==data_source.SCHWAB else (SANDBOX if sandbox else "Webull")
    now=int(time.time()*1000)
    spot_time=data.get("spot_time")
    data.update(source=label,data_source=dict(choice.as_dict(),label=label,
        quote_age_ms=data_source.quote_age_ms(contracts,now),
        spot_age_ms=(now-int(spot_time)) if spot_time else None,
        delayed=bool(data.get("delayed")) or sandbox or any(
            isinstance(c,dict) and ((c.get("delay") or 0)>0 or c.get("delayed")) for c in contracts)))
    return data


def chain(db,symbol,expiry=None,count=10,center=None,*,source=None):
    """Sync chain for worker-thread callers. Schwab via the app loop bridge, else Webull."""
    resolver=data_source.get_resolver()
    choice=resolver.choose(source)
    if choice.source==data_source.SCHWAB:
        from . import schwab
        try:
            data=resolver.run_sync(lambda: schwab.get_client().chain(symbol,expiry,count,center,today=today()))
        except Exception as error:
            if choice.strict:
                raise
            choice=choice.fallback(resolver.note_failure(error))
        else:
            resolver.note_success()
            _record_iv_locally(db,data["contracts"])
            return describe(data,choice)
    return describe(webull_chain(db,symbol,expiry,count,center),choice)


async def chain_async(db,symbol,expiry=None,count=10,center=None,*,source=None,client=None):
    """GET /api/options: Schwab real-time chain by default; Webull (in a worker thread) as the fallback.
    An explicit source='schwab' surfaces Schwab errors instead of falling back."""
    resolver=data_source.get_resolver()
    choice=resolver.choose(source)
    if choice.source==data_source.SCHWAB:
        try:
            data=await schwab_chain(db,symbol,expiry,count,center,client=client)
            resolver.note_success()
            return describe(data,choice)
        except Exception as error:
            if choice.strict:
                raise
            choice=choice.fallback(resolver.note_failure(error))
    return describe(await asyncio.to_thread(webull_chain,db,symbol,expiry,count,center),choice)


def webull_chain(db,symbol,expiry=None,count=10,center=None):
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
    data=_webull_quotes(db,[r["symbol"] for r in selected])
    return dict(spot=spot,spot_time=spot_time,dates=dates,expiry=expiry,contracts=[data.get(r["symbol"],r) for r in selected])


def _record_iv_locally(db,rows):
    """record_iv() for Schwab rows: a local SQLite error is not a Schwab failure (no cooldown, no fallback)."""
    try:
        return record_iv(db,rows)
    except sqlite3.Error as error:
        log.warning("Could not store option IV samples (%s).", type(error).__name__)
        return rows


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
    """Schwab source (real-time OPRA with Greeks). Same shape as chain(); read-only."""
    from . import schwab
    data=await (client or schwab.get_client()).chain(symbol,expiry,count,center,today=today())
    await asyncio.to_thread(_record_iv_locally,db,data["contracts"])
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
