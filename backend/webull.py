"""Read US stock snapshots and historical candles from Webull OpenAPI."""

import argparse
import base64
from datetime import UTC, datetime
import hmac
from hashlib import sha256
from http.client import HTTPSConnection, HTTPException
import json
from math import isfinite
from pathlib import Path
import re
from urllib.parse import quote, urlencode
from uuid import uuid4

from .observations import DEFAULT_DB_PATH, initialize_database, record_observation
from .settings import setting


HOST = "api.webull.com"
PAPER_HOST = "api.sandbox.webull.com"
SNAPSHOTS = "/market-data/stocks/snapshots/list"
BARS = "/market-data/stocks/bars/list"
ERRORS = {
    "unconfigured": "Set WEBULL_API_KEY and WEBULL_API_SECRET locally.",
    "unauthorized": "Webull rejected authentication. Check the OpenAPI credentials and UTC clock.",
    "token": "Webull requires a verified access token. See docs/webull.md.",
    "forbidden": "Webull denied access. Check the OpenAPI US stock market data subscription and permissions.",
    "subscription": "Webull reports MARKET_DATA_NOT_SUBSCRIBED. Check US stock snapshot access for this OpenAPI key.",
    "limited": "Webull rate limit reached. Retry later.",
    "unavailable": "Webull could not be reached or returned a service error.",
    "empty": "Webull returned no matching stock snapshot.",
    "invalid": "Webull returned an invalid snapshot or rejected the request.",
}


class WebullError(Exception):
    def __init__(self, status, http_status=None):
        self.http_status = http_status
        self.status = status
        suffix = f" (HTTP {http_status})" if http_status else ""
        super().__init__(ERRORS[status] + suffix)


def signed_headers(path, params, key, secret, timestamp, nonce, body=None, *, host=HOST):
    headers = {
        "host": host, "x-app-key": key, "x-timestamp": timestamp,
        "x-signature-algorithm": "HMAC-SHA256", "x-signature-version": "1.0",
        "x-signature-nonce": nonce,
    }
    pairs = "&".join(f"{k}={v}" for k, v in sorted((params | headers).items()))
    suffix = "&" + sha256(body).hexdigest().upper() if body else ""
    payload = quote(f"{path}&{pairs}{suffix}", safe="").encode()
    signature = hmac.digest((secret + "&").encode(), payload, "sha256")
    return {**headers, "x-signature": base64.b64encode(signature).decode(), "x-version": "v3"}


def normalize_snapshot(rows, ticker):
    if not isinstance(rows, list):
        raise WebullError("invalid")
    matches = [row for row in rows if isinstance(row, dict) and row.get("symbol") == ticker]
    if not matches:
        raise WebullError("empty")
    if len(matches) != 1:
        raise WebullError("invalid")
    row = matches[0]
    try:
        price = float(str(row["price"]))
        millis = int(str(row["last_trade_time"]))
        if not isfinite(price) or price <= 0 or millis < 1_000_000_000_000:
            raise ValueError
        datetime.fromtimestamp(millis / 1000, UTC)
    except (KeyError, ValueError, OverflowError, OSError):
        raise WebullError("invalid") from None
    # Keep only trade fields. A changing bid with an unchanged trade isn't a new trade.
    message = {"id": ticker, "price": price, "time": millis, "kind": "stock_snapshot"}
    volume = str(row.get("volume", ""))
    if volume.isascii() and volume.isdecimal() and len(volume) <= 19:
        message["day_volume"] = int(volume)
    return message


def _market_request(path, params, body=None, *, paper=False):
    host, prefix = (PAPER_HOST, "WEBULL_PAPER_") if paper else (HOST, "WEBULL_")
    key, secret = setting(prefix + "API_KEY"), setting(prefix + "API_SECRET")
    if not key or not secret:
        raise WebullError("unconfigured")
    headers = signed_headers(path, params, key, secret,
                             datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), uuid4().hex, body, host=host)
    if token := setting(prefix + "ACCESS_TOKEN"):
        headers["x-access-token"] = token
    # A fixed HTTPS destination and no redirects keep signed headers on the Webull host.
    connection = HTTPSConnection(host, timeout=10)
    try:
        if body is None:
            connection.request("GET", path + ("?" + urlencode(params) if params else ""), headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            detail = response.read(8192).lower()
            if response.status == 401 and b"x-access-token" in detail:
                raise WebullError("token", 401)
            if response.status == 403 and b"market_data_not_subscribed" in detail:
                raise WebullError("subscription", 403)
            status = {401: "unauthorized", 403: "forbidden", 429: "limited"}.get(
                response.status, "unavailable" if response.status >= 500 else "invalid")
            raise WebullError(status, response.status)
        rows = json.loads(response.read(1_000_000))
    except (OSError, HTTPException):
        raise WebullError("unavailable") from None
    except (ValueError, UnicodeError):
        raise WebullError("invalid") from None
    finally:
        connection.close()
    return rows


def snapshot(ticker):
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", ticker):
        raise ValueError("Supply one US stock symbol.")
    return normalize_snapshot(_market_request(SNAPSHOTS, {"category": "US_STOCK", "symbols": ticker}), ticker)


def stock_minutes(ticker, session, count=1200, *, paper=False):
    body = json.dumps({"symbols": [ticker], "category": "US_STOCK", "timespan": "M1",
                       "count": count, "real_time_required": True, "trading_sessions": session},
                      separators=(",", ":")).encode()
    groups = _market_request(BARS, {}, body, paper=paper)
    if isinstance(groups, dict):
        groups = groups.get("result")
    if not isinstance(groups, list):
        raise WebullError("invalid")
    for group in groups:
        if isinstance(group, dict) and group.get("symbol") == ticker:
            rows = group.get("result")
            if isinstance(rows, list) and rows:
                return rows
    raise WebullError("empty")


def check_paper():
    """Return only sanitized sandbox results. No identifiers, trading calls or storage."""
    def accounts():
        rows = _market_request("/trading/accounts/list", {}, paper=True)
        if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("account_id") for r in rows):
            raise WebullError("invalid")
        return {"count": len(rows)}

    def bars():
        rows = stock_minutes("AAPL", "RTH", 5, paper=True)
        try:
            latest = max(datetime.fromisoformat(row["time"]) for row in rows)
        except (KeyError, TypeError, ValueError):
            raise WebullError("invalid") from None
        return {"count": len(rows), "latest": latest.isoformat()}

    result = {}
    for name, probe in (("accounts", accounts), ("bars", bars)):
        try:
            result[name] = {"status": "ok", **probe()}
        except WebullError as error:
            result[name] = {"status": error.status, "http": error.http_status}
    result["checked_at"] = datetime.now(UTC).isoformat()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticker", nargs="?", default="AAPL")
    parser.add_argument("--record", action="store_true", help="Also save this observation to SQLite")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--paper-check", action="store_true", help="Check sandbox accounts and AAPL bars, read only")
    args = parser.parse_args()
    if args.paper_check:
        print(json.dumps(check_paper()))
        return
    try:
        message = snapshot(args.ticker.strip().upper())
        received = datetime.now(UTC)
    except (WebullError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps({**message, "trade_utc": datetime.fromtimestamp(message["time"] / 1000, UTC).isoformat(),
                      "received_utc": received.isoformat()}))
    if args.record:
        initialize_database(args.db)
        row = record_observation(args.db, message, received)
        print(f"Stored observation {row}." if row else "Unchanged snapshot already recorded.")


if __name__ == "__main__":
    main()
