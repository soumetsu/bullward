"""The write requests to Schwab: place, cancel and preview one order. Only ``backend/live_execution.py`` may import this
(a static test checks it), and it asks its locks before every call.

It is also checked at run time: only the gateway can make a ``SchwabOrders``, and no request leaves while lock 1, the
gateway's code constant, is not True.

One call is one attempt: no retry, no redirect, no proxy, and a new connection each time, so a request can never be sent a
second time over a stale pooled one. The account comes from the identity vault, the access token from the shared
``SchwabClient``. Schwab has no client order id: a new order is known only by the ``Location`` header of the answer, and
without a readable one its outcome is ``unknown``. Endpoint details: docs R0 broker research (secondary sources).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
import logging
import re
import sys
from urllib.parse import quote, unquote

import httpx2 as httpx

from ..schwab import SchwabClient, SchwabError, get_client, to_schwab_symbol
from . import redaction
from .base import parse_json, rows_of, text
from .identity import Identities

log = logging.getLogger("bullward.brokers.schwab_orders")

ORIGIN = "https://api.schwabapi.com"
ACCOUNTS = "/trader/v1/accounts"
_HASH = "(?:[A-Za-z0-9_-]|%3D)+"        # as the reader accepts it, with "=" quoted: never a dot segment
REQUESTS = re.compile(rf"POST {ACCOUNTS}/{_HASH}/(?:orders|previewOrder)|(?:DELETE|PUT) {ACCOUNTS}/{_HASH}/orders/[0-9]+")
GATEWAY = f"{__package__.rpartition('.')[0]}.live_execution"
TIMEOUT_SECONDS = 30.0
CONNECT_SECONDS = 5.0
REFUSALS = frozenset({400, 401, 403, 404, 422, 429})        # Schwab answered that it did not take the request
UNSENT = (httpx.ConnectError, httpx.ConnectTimeout)         # there was no connection, so nothing went out
INSTRUCTIONS = {("equity", "buy"): "BUY", ("equity", "sell"): "SELL",
                ("option", "buy"): "BUY_TO_OPEN", ("option", "sell"): "SELL_TO_CLOSE"}
DURATIONS = {"day": "DAY", "gtc": "GOOD_TILL_CANCEL"}

_transport = None       # test hook: an httpx transport in place of the network


@dataclass(frozen=True)
class Receipt:
    """What one request led to. ``accepted``: Schwab took it. ``refused``: Schwab said no. ``unsent``: it never left this
    machine. ``unknown``: it may or may not have been carried out."""
    outcome: str
    message: str
    order_id: str | None = field(default=None, repr=False)      # memory only
    status: int | None = None
    correl_id: str | None = None
    body: dict | None = field(default=None, repr=False)


def order_json(intent) -> dict:
    """Schwab's order from the stored intent and nothing else."""
    def price(value):
        value = Decimal(value)
        return format(value, ".2f" if value >= 1 or intent["asset_type"] == "option" else ".4f")

    order = {"orderType": intent["order_type"].upper(), "session": "NORMAL", "duration": DURATIONS[intent["time_in_force"]],
             "orderStrategyType": "SINGLE", "complexOrderStrategyType": "NONE"}
    if intent["limit_price"] is not None:
        order["price"] = price(intent["limit_price"])
    if intent["stop_price"] is not None:
        order["stopPrice"] = price(intent["stop_price"])
    return {**order, "orderLegCollection": [{
        "instruction": INSTRUCTIONS[intent["asset_type"], intent["side"]], "quantity": intent["quantity"],
        "instrument": {"symbol": to_schwab_symbol(intent["instrument"]), "assetType": intent["asset_type"].upper()}}]}


class SchwabOrders:
    provider = "schwab"

    def __init__(self, identities: Identities, client: SchwabClient | None = None):
        if sys._getframe(1).f_globals.get("__name__") != GATEWAY:
            raise RuntimeError("Only the live execution gateway may write to Schwab.")
        self.identities, self._client = identities, client
        redaction.guard_http_logs()

    @property
    def client(self) -> SchwabClient:
        return self._client or get_client()

    async def place(self, fingerprint: str, order: dict, *, preflight_check=None) -> Receipt:
        return await self._submit("POST", fingerprint, "/orders", order, preflight_check)

    async def replace(self, fingerprint: str, order_id: str, order: dict, *, preflight_check=None) -> Receipt:
        if not re.fullmatch(r"[0-9]+", order_id or ""):
            return Receipt("unsent", "This order has no usable Schwab id.")
        return await self._submit("PUT", fingerprint, f"/orders/{order_id}", order, preflight_check)

    async def _submit(self, method, fingerprint, suffix, order, preflight_check):
        receipt = await self._send(method, fingerprint, suffix, order, preflight_check=preflight_check)
        if receipt.outcome == "accepted" and receipt.order_id is None:
            return Receipt("unknown", "Schwab's answer names no order.", None, receipt.status, receipt.correl_id)
        return receipt

    async def cancel(self, fingerprint: str, order_id: str) -> Receipt:
        """``accepted`` means that Schwab took the request, not that the order is cancelled or had no fill."""
        if not re.fullmatch(r"[0-9]+", order_id or ""):
            return Receipt("unsent", "This order has no usable Schwab id.")
        return await self._send("DELETE", fingerprint, f"/orders/{order_id}")

    async def preview(self, fingerprint: str, order: dict) -> Receipt:
        return await self._send("POST", fingerprint, "/previewOrder", order)

    async def _send(self, method: str, fingerprint: str, suffix: str, order: dict | None = None, *, preflight_check=None) -> Receipt:
        if getattr(sys.modules.get(GATEWAY), "LIVE_EXECUTION_ACTIVATION_ALLOWED", None) is not True:
            return Receipt("unsent", "Live execution is locked in the code.")
        hashed = (self.identities.resolve(self.provider, fingerprint) or {}).get("hash")
        if not hashed:
            return Receipt("unsent", "Schwab gave no usable hash for this account.")
        path = f"{ACCOUNTS}/{quote(hashed, safe='')}{suffix}"
        if not REQUESTS.fullmatch(f"{method} {path}"):
            return Receipt("unsent", "This request is not allowed.")
        try:
            token = await self.client.access_token()
            redaction.register(token)
            await self.client.limiter.acquire()
        except SchwabError as error:
            return Receipt("unsent", redaction.redact(str(error)))
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS), httpx.AsyncClient(
                    transport=_transport or httpx.AsyncHTTPTransport(retries=0), trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(TIMEOUT_SECONDS, connect=CONNECT_SECONDS)) as http:
                if preflight_check is not None:
                    try:
                        problem = preflight_check()
                    except Exception as error:
                        log.error("Schwab dispatch authorization failed (%s).", type(error).__name__)
                        return Receipt("unsent", "LIVE dispatch authorization could not be verified.")
                    if problem:
                        return Receipt("unsent", problem)
                response = await http.request(method, ORIGIN + path, json=order, headers={
                    "Authorization": f"Bearer {token}", "Accept": "application/json"})
        except UNSENT as error:
            return Receipt("unsent", f"Schwab could not be reached ({type(error).__name__}).")
        except (httpx.HTTPError, TimeoutError) as error:
            log.warning("Schwab %s: no answer (%s).", method, type(error).__name__)
            return Receipt("unknown", f"Schwab did not answer ({type(error).__name__}).")
        return self._receipt(method, path, response)

    def _receipt(self, method: str, path: str, response: httpx.Response) -> Receipt:
        status, correl_id = response.status_code, response.headers.get("Schwab-Client-CorrelId", "")
        correl_id = correl_id if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", correl_id) else None
        log.info("Schwab %s answered %d (Schwab-Client-CorrelId %s).", method, status, correl_id or "missing")
        if status == 401:
            self.client.invalidate_access()         # the next request gets a new token; this one is not repeated
        body = None
        try:
            body = parse_json(response.content) if response.content else None
        except ValueError:
            pass
        body = body if isinstance(body, dict) else None
        if status in REFUSALS:
            reasons = "; ".join(_reasons(body))
            return Receipt("refused", f"Schwab refused the request ({status}){': ' + reasons if reasons else '.'}", None,
                           status, correl_id)
        if not 200 <= status < 300:
            return Receipt("unknown", f"Schwab's answer ({status}) does not say what happened.", None, status, correl_id)
        found = re.fullmatch(rf"(?:{re.escape(ORIGIN)})?(/[^?#]+)/([0-9]+)", response.headers.get("Location", ""))
        collection = path.rsplit("/", 1)[0] if method == "PUT" else path
        order_id = found[2] if found and unquote(found[1]) == unquote(collection) else None
        if method == "PUT" and order_id == path.rsplit("/", 1)[1]:
            order_id = None
        return Receipt("accepted", "Schwab took the request.", order_id, status, correl_id, body)


def _reasons(body: dict | None) -> list[str]:
    """Schwab's own words about a refusal: untrusted text, shortened and redacted, only ever shown."""
    errors = (body or {}).get("errors")
    named = [text(row.get("detail")) or text(row.get("title")) or text(row.get("message")) for row in rows_of(errors)]
    named += [text(error) for error in errors if isinstance(error, str)] if isinstance(errors, list) else []
    return [redaction.redact(reason) for reason in [text((body or {}).get("message")), *named] if reason][:5]


def preview_messages(body: dict | None) -> tuple[list[str], list[str]]:
    """(what Schwab would reject, what it warns about) in an order preview."""
    result = (body or {}).get("orderValidationResult")
    result = result if isinstance(result, dict) else {}

    def messages(*names):
        rows = [row for name in names for row in rows_of(result.get(name))]
        shown = (text(row.get("activityMessage")) or text(row.get("message")) or text(row.get("validationRuleName"))
                 for row in rows)
        return [redaction.redact(message or "No reason given.") for message in shown][:10]
    return messages("rejects"), messages("reviews", "warns", "alerts")
