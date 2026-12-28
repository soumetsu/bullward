"""Shared read-only tools. Profile and selected book come from the app, never model arguments."""
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import re
import sqlite3

from . import stocks, webull
from .workspace import workspace

PROMPT = Path(__file__).with_name("assistant_prompt.md").read_text(encoding="utf-8")
KINDS = ("portfolios", "market", "search", "chart")


def portfolios(db, profile, book, query):
    books = [p for p in workspace(db)["portfolios"] if p["profile_id"] == profile]
    names = [p["name"] for p in books]
    matches = [p for p in books if (p["name"].casefold() == query.casefold() if query else p["id"] == book)]
    result = {"paper_portfolios": names, "as_of": datetime.now(UTC).isoformat()}
    if len(matches) != 1:
        return dict(result, error="Select a portfolio or specify its exact unique name.")
    p = matches[0]
    result.update({k:p[k] for k in ("name","cash","value","gain_loss","day_change","day_change_percent",
                                   "since_import","estimated","automated_symbols","risk_level")})
    result["positions"] = p["position_details"]
    result["option_or_sandbox_orders"]=[{k:v for k,v in t.items() if k!="ref"} for t in p.get("tickets",[])[:10]]
    if p.get("webull"):
        result.update(venue="Webull sandbox",synced=p["synced"],gain_loss_scope="open positions only")
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        result["recent_orders"] = [dict(row) for row in conn.execute("""
            SELECT o.symbol,o.action,o.quantity,o.order_type,o.trigger_price,o.status,o.submitted_at,
                   o.reason,f.price AS fill_price,f.executed_at FROM paper_orders o
            LEFT JOIN paper_fills f ON f.order_id=o.id WHERE o.account_id=? ORDER BY o.id DESC LIMIT 10
        """,(p["id"],))]
    return result


def lookup(db, profile, book, kind, query="", chart=None):
    query = query.strip() if isinstance(query,str) else ""
    if kind == "chart":
        return chart or {"error":"No open chart. Request Webull bars by ticker."}
    if kind == "portfolios":
        if not profile:
            return {"error":"No active workstation profile."}
        return portfolios(db,profile,book,query)
    if kind == "search" and 0 < len(query) <= 100:
        return stocks.search(query)
    symbol = query.upper()
    if kind != "market" or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}",symbol):
        return {"error":"Choose portfolios, chart, search with a name, or market with one US ticker."}
    result = {"source":"Webull", "symbol":symbol, "session_for_bars":"regular", "interval":"1m"}
    try:
        quote = webull.snapshot(symbol)
        result.update(price=quote["price"],trade_time=datetime.fromtimestamp(quote["time"]/1000,UTC).isoformat())
    except webull.WebullError as exc:
        result["quote_error"] = exc.status
    try:
        rows = sorted(webull.stock_minutes(symbol,"RTH",60),key=lambda r:r["time"])
        result["bars"] = [{k:r.get(k) for k in ("time","open","high","low","close","volume")} for r in rows[-60:]]
        result["note"] = "Latest bar may still be forming."
    except (webull.WebullError, KeyError, TypeError, ValueError):
        result["bars_error"] = "Minute bars unavailable."
    return result
