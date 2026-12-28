"""The write requests to Webull: place, cancel and preview one order. Only ``backend/live_execution.py`` may import this (a
static test checks it), and it still refuses every Webull account, so nothing calls these functions yet.

The rules are those of the Schwab transport: only the gateway can make a ``WebullOrders``, no request leaves while lock 1 is
not True, and one call is one attempt, without a retry, a redirect, a proxy or a pooled connection.

Webull takes an order id of ours (``client_order_id``, up to 32 characters, unique in the account): the id of the intent.
After a lost answer the order is looked for by that id and never sent again. "Took the request" means only that it passed
the first checks: the order can still end as FAILED, which only the order list says. A cancel works by the same id, and only
for orders that came through this interface.

Source: Webull's OpenAPI documentation as read on December 23, 2026. It was never tried on a production account.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
import json
import logging
import re
import sys
import time
from uuid import uuid4

import httpx2 as httpx

from ..schwab import RateLimiter, SchwabError
from ..webull import HOST, signed_headers
from . import redaction
from .base import BrokerError, option_fields, parse_json, text
from .identity import Identities
from .schwab_orders import CONNECT_SECONDS, GATEWAY, TIMEOUT_SECONDS, UNSENT, Receipt
from .webull_live import credentials

log = logging.getLogger("bullward.brokers.webull_orders")

UNAVAILABLE = "Webull live trading is not available for this account."
PLACE, CANCEL, PREVIEW = "/trading/orders/place", "/trading/orders/cancel", "/trading/orders/preview"
REPLACE = "/trading/orders/replace"
RATES = {PLACE: (500, 60.0), CANCEL: (500, 60.0), REPLACE: (120, 60.0), PREVIEW: (120, 10.0)}
MAX_WAIT = 10.0         # seconds one request may wait for its rate limit
REFUSALS = frozenset({400, 401, 403, 404, 417, 429})        # Webull answered that it did not take the request
TWICE = re.compile(r"duplicat|repeat|already|client.?order.?id|(?<!not )\bexists?\b", re.I)      # it may have this order: not "refused"
ORDER_TYPES = {"market": "MARKET", "limit": "LIMIT", "stop": "STOP_LOSS", "stop_limit": "STOP_LOSS_LIMIT"}
INTENTS = {"buy": "BUY_TO_OPEN", "sell": "SELL_TO_CLOSE"}   # nothing here opens a short position
# Index options with two kinds of contract on one date (settled in the morning or the afternoon). Webull's order names only
# the index, the date and the strike, so it cannot say which one is meant.
INDEXES = frozenset({"SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "VIX", "VIXW"})
_REFERENCE = re.compile(r"[0-9a-f]{32}")
_limiters: dict[tuple[str, str], RateLimiter] = {}          # (app key, path) -> its limiter (memory only)
_transport = None       # tests only


def unsupported(intent) -> str | None:
    """Why this order cannot go to Webull, or None. Its pages disagree about option orders, so the stricter one counts."""
    if intent["asset_type"] != "option":
        return None
    fields = option_fields(intent["instrument"])
    if fields is None or not re.fullmatch(r"[A-Z]+", fields["underlying"]) or fields["underlying"] in INDEXES:
        return "Webull's order cannot name this contract for certain. Trade it in the Webull app."
    if intent["order_type"] == "market":
        return "Webull takes no market orders for options. Use a limit order."
    if intent["side"] == "sell" and intent["time_in_force"] != "day":
        return "Webull takes orders that sell options for one day only."
    return None


def order_json(intent) -> dict:
    """Webull's order from the stored intent and nothing else. Its ``client_order_id`` is added when it is sent."""
    if reason := unsupported(intent):
        raise ValueError(reason)

    def price(value):
        value = Decimal(value)
        return format(value, ".2f" if value >= 1 or intent["asset_type"] == "option" else ".4f")

    common = {"side": intent["side"].upper(), "quantity": str(intent["quantity"]), "market": "US",
              "instrument_type": intent["asset_type"].upper()}
    order = {**common, "combo_type": "NORMAL", "entrust_type": "QTY", "order_type": ORDER_TYPES[intent["order_type"]],
             "time_in_force": {"day": "DAY", "gtc": "GTC"}[intent["time_in_force"]], "support_trading_session": "CORE",
             "symbol": intent["instrument"]}
    if intent["limit_price"] is not None:
        order["limit_price"] = price(intent["limit_price"])
    if intent["stop_price"] is not None:
        order["stop_price"] = price(intent["stop_price"])
    if intent["asset_type"] == "equity":
        return order
    fields = option_fields(intent["instrument"])
    strike = fields["strike"]
    return {**order, "symbol": fields["underlying"], "option_strategy": "SINGLE", "position_intent": INTENTS[intent["side"]],
            "legs": [{**common, "symbol": fields["underlying"],
                      "strike_price": format(strike, ".2f" if strike == round(strike, 2) else ".3f"),
                      "option_expire_date": fields["expiry"].isoformat(), "option_type": fields["option_type"]}]}


class WebullOrders:
    provider = "webull"

    def __init__(self, identities: Identities):
        if sys._getframe(1).f_globals.get("__name__") != GATEWAY:
            raise RuntimeError("Only the live execution gateway may write to Webull.")
        self.identities = identities
        redaction.guard_http_logs()

    async def place(self, fingerprint: str, order: dict, reference: str) -> Receipt:
        """``reference``: the id of the intent. Webull knows the order by it from now on."""
        return await self._send(PLACE, fingerprint, reference, {"new_orders": [{**order, "client_order_id": reference}]})

    async def cancel(self, fingerprint: str, reference: str) -> Receipt:
        """``accepted`` means that Webull took the request, not that the order is cancelled or had no fill."""
        return await self._send(CANCEL, fingerprint, reference, {"client_order_id": reference})

    async def replace(self, fingerprint: str, order: dict, reference: str) -> Receipt:
        return await self._send(REPLACE, fingerprint, reference, {"modify_orders": [{**order, "client_order_id": reference}]})

    async def preview(self, fingerprint: str, order: dict) -> Receipt:
        """Only an estimate of the cost and the fee. ``refused`` carries the reason why Webull would not take the order."""
        reference = uuid4().hex         # of no intent: a preview must not use up the id of an order
        return await self._send(PREVIEW, fingerprint, reference, {"new_orders": [{**order, "client_order_id": reference}]})

    async def _send(self, path: str, fingerprint: str, reference: str, content: dict) -> Receipt:
        if getattr(sys.modules.get(GATEWAY), "LIVE_EXECUTION_ACTIVATION_ALLOWED", None) is not True:
            return Receipt("unsent", "Live execution is locked in the code.")
        if not _REFERENCE.fullmatch(reference or ""):
            return Receipt("unsent", "This order has no usable id.")
        account = (self.identities.resolve(self.provider, fingerprint) or {}).get("id")
        if not account:
            return Receipt("unsent", "Webull does not list this account.")
        try:
            key, secret, token = credentials(time.time())
            await _limiters.setdefault((key, path), RateLimiter(*RATES[path])).acquire(MAX_WAIT)
        except BrokerError as error:
            return Receipt("unsent", redaction.redact(str(error)))
        except SchwabError:             # the limiter's own error, whoever uses it
            return Receipt("unsent", "The Webull request budget is used up.")
        body = json.dumps({"account_id": account, **content}, separators=(",", ":")).encode()       # signed as it is sent
        headers = signed_headers(path, {}, key, secret, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), uuid4().hex, body,
                                 host=HOST)
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS), httpx.AsyncClient(
                    transport=_transport or httpx.AsyncHTTPTransport(retries=0), trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(TIMEOUT_SECONDS, connect=CONNECT_SECONDS)) as http:
                response = await http.post(f"https://{HOST}{path}", content=body, headers={
                    **headers, "x-access-token": token, "Content-Type": "application/json", "Accept": "application/json"})
        except UNSENT as error:
            return Receipt("unsent", f"Webull could not be reached ({type(error).__name__}).")
        except (httpx.HTTPError, TimeoutError) as error:
            log.warning("Webull %s: no answer (%s).", path, type(error).__name__)
            return Receipt("unknown", f"Webull did not answer ({type(error).__name__}).")
        return _receipt(path, reference, response)


def _receipt(path: str, reference: str, response: httpx.Response) -> Receipt:
    status = response.status_code
    log.info("Webull %s answered %d.", path, status)
    try:
        body = parse_json(response.content) if response.content else None
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    if status in REFUSALS:
        said = [text(body.get("error_code")), text(body.get("message"))]        # untrusted: shortened, redacted, only shown
        reason = "; ".join(redaction.redact(part) for part in said if part)
        if path == PLACE and any(part and TWICE.search(part) for part in said):
            return Receipt("unknown", f"Webull may already have this order ({status}): {reason}", None, status)
        return Receipt("refused", f"Webull refused the request ({status}){': ' + reason if reason else '.'}", None, status)
    if status != 200:
        return Receipt("unknown", f"Webull's answer ({status}) does not say what happened.", None, status)
    if path == PREVIEW:
        return Receipt("accepted", "Webull gave an estimate.", None, status, body=body)
    order_id = text(body.get("order_id"))
    if body.get("client_order_id") != reference or path == PLACE and order_id is None:
        return Receipt("unknown", "Webull's answer does not name this order.", None, status)
    redaction.register(order_id, orders=True)
    return Receipt("accepted", "Webull took the request.", order_id, status)
