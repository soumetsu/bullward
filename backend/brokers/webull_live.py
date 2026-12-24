"""Webull production accounts, balances, positions and orders, read-only.

A client of its own, separate from market data and the sandbox: its own credential names (``WEBULL_LIVE_APP_KEY``,
``WEBULL_LIVE_APP_SECRET``), its own token file and an allow-list of exact GET paths. It holds no path that writes. It is
off until ``WEBULL_LIVE_READ_ENABLED=1``.

Webull allows one production app key per user, so these credentials may be the very key other production code uses. All
reads with one key therefore share one limiter, whatever the path or the reader instance.

It never creates, checks or renews a Webull access token (that needs a phone approval, see ``backend/webull_login.py``). The
owner-approved token is read from ``backend/data/webull-live-token.json`` (``WEBULL_LIVE_TOKEN_PATH``):
``{"token": "...", "expires_at": <ms>}``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import threading
import time
from uuid import uuid4

import httpx2 as httpx

from .. import settings
from ..schwab import RateLimiter
from ..webull import HOST, signed_headers
from .base import (TERMINAL, Balances, BrokerAccount, BrokerError, Capabilities, ConnectionState as State, Leg, Order,
                   Page, Position, classify, clock_ahead, day, dec, first, moment, newest, option_fields, parse_json,
                   rows_of, stamp, stated_balances, text, unreadable)
from . import redaction
from .identity import Identities, mask

ACCOUNTS = "/trading/accounts/list"
BALANCES = "/trading/assets/balances/get"
POSITIONS = "/trading/assets/positions/list"
OPEN_ORDERS = "/trading/orders/open-orders/list"
ORDER_HISTORY = "/trading/orders/historical-orders/list"
ORDER_DETAIL = "/trading/orders/get"
READ_ROUTES = frozenset({ACCOUNTS, BALANCES, POSITIONS, OPEN_ORDERS, ORDER_HISTORY, ORDER_DETAIL})     # GET only
RATE, RATE_WINDOW = 2, 2.1      # Webull documents 2 per 2 s for each of these paths; here it covers all of them together
_limiters: dict[str, RateLimiter] = {}      # app key -> its one limiter (memory only)
DEFAULT_TOKEN_PATH = "backend/data/webull-live-token.json"
TIMEOUT = httpx.Timeout(6.0, connect=3.0)
MAX_BYTES = 8_000_000
MAX_WAIT = 20.0         # seconds one request may wait for its rate limit
OPEN_PAGES = 20
HISTORY_PAGES = 5
DETAIL_READS = 5
POSITION_LIMIT = 100    # no pagination is documented; a list this long may be cut off (backend/venues.py)
AMOUNTS = ("total_quantity", "filled_quantity", "filled_price")
WORKING = frozenset({"pending", "submitted", "partial_filled"})


class WebullLiveReader:
    provider = "webull"
    order_days = 7      # open orders of any age come from their own list

    def __init__(self, identities: Identities, *, transport=None, clock=time.time, sleep=asyncio.sleep,
                 new_limiter=lambda: RateLimiter(RATE, RATE_WINDOW)):
        self.identities, self.transport, self.clock, self.sleep = identities, transport, clock, sleep
        self.new_limiter = new_limiter
        self._ahead: timedelta | None = None        # see ``Page.ahead``, of the last answer
        self._lock = threading.Lock()
        self._http: httpx.AsyncClient | None = None
        self._http_loop: asyncio.AbstractEventLoop | None = None
        redaction.guard_http_logs()

    def capabilities(self, fingerprint: str) -> Capabilities:
        return Capabilities(fills="aggregate", settled_cash=True, positions_day_pnl=False)

    # ----- requests

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._http is None or self._http.is_closed or self._http_loop is not loop:
                self._http = httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport, follow_redirects=False,
                                               trust_env=False,
                                               limits=httpx.Limits(max_connections=2, max_keepalive_connections=1))
                self._http_loop = loop
            return self._http

    def drop_cached(self) -> None:
        """No response is kept."""

    def describe(self, account: BrokerAccount) -> BrokerAccount:
        return account      # the account list states everything

    def login_stamp(self) -> str | None:
        """A digest of the credentials themselves, the same in every process: a token file that is only written again is
        not a new login. None when live reading is off or a credential is missing."""
        if settings.setting("WEBULL_LIVE_READ_ENABLED") != "1":
            return None
        key, secret = settings.setting("WEBULL_LIVE_APP_KEY"), settings.setting("WEBULL_LIVE_APP_SECRET")
        token, _expires = _read_token(token_path())
        return sha256(json.dumps([key, secret, token]).encode()).hexdigest() if key and secret and token else None

    async def aclose(self) -> None:
        with self._lock:
            client, self._http, self._http_loop = self._http, None, None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _pace(self, key: str) -> None:
        limiter, waited = _limiters.setdefault(key, self.new_limiter()), 0.0
        while (wait := limiter.reserve()) > 0:
            wait += 0.01        # a remainder of a rounding error must still move the clock
            waited += wait
            if waited > MAX_WAIT:
                raise BrokerError(State.RATE_LIMITED, "The Webull request budget is used up.", sent=False)
            await self.sleep(wait)

    async def _get(self, path: str, params: dict[str, str]):
        if path not in READ_ROUTES:
            raise BrokerError(State.PROVIDER_ERROR, "This Webull path is not one of the read-only account paths.",
                              sent=False)
        key, secret, token = credentials(self.clock())
        await self._pace(key)
        headers = signed_headers(path, params, key, secret,
                                 datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                 uuid4().hex, host=HOST)
        headers["x-access-token"] = token
        try:
            response = await self._client().get(f"https://{HOST}{path}", params=params, headers=headers)
        except httpx.HTTPError as error:
            raise BrokerError(State.PROVIDER_ERROR, f"Webull could not be reached ({type(error).__name__}).") from None
        self._ahead = clock_ahead(response, datetime.fromtimestamp(self.clock(), UTC))
        if response.status_code != 200:
            raise _broker_error(response)
        try:
            if len(response.content) > MAX_BYTES:
                raise ValueError
            return parse_json(response.content)
        except ValueError:
            raise BrokerError(State.PROVIDER_ERROR, "Webull returned an unreadable response.") from None

    async def _pages(self, path: str, params: dict[str, str], limit: int) -> tuple[list[dict], bool]:
        """Every row of a list, following ``pagination_key``; False when pages are missing."""
        rows, key, seen = [], None, set()
        for _ in range(limit):
            body = await self._get(path, {**params, "pagination_key": key} if key else params)
            found, key = (body.get("data"), _next_key(body)) if isinstance(body, dict) else (body, None)
            if not isinstance(found, list) or not all(isinstance(row, dict) for row in found):
                raise BrokerError(State.PROVIDER_ERROR, "Webull returned an unexpected list.")
            rows += found
            if not key:
                return rows, True
            if key in seen:
                break
            seen.add(key)
        return rows, False

    def _params(self, fingerprint: str) -> dict[str, str]:
        entry = self.identities.resolve(self.provider, fingerprint)
        if not entry:
            raise BrokerError(State.PROVIDER_ERROR, "Webull does not list this account.", sent=False)
        return {"account_id": entry["id"]}

    # ----- reads

    async def accounts(self) -> tuple[BrokerAccount, ...]:
        rows, _complete = await self._pages(ACCOUNTS, {}, 1)
        entries = [{"id": text(row.get("account_id")), "number": text(row.get("account_number"))} for row in rows]
        if any(entry["id"] is None for entry in entries):
            raise BrokerError(State.PROVIDER_ERROR, "Webull listed an account without an id.")
        fingerprints = self.identities.remember(self.provider, entries)
        return tuple(BrokerAccount(self.provider, fingerprint, mask(entry["number"] or entry["id"]), _account_type(row))
                     for fingerprint, entry, row in zip(fingerprints, entries, rows))

    async def balances(self, fingerprint: str) -> Balances:
        as_of = datetime.now(UTC)       # before the wait for the rate limit, so the data never looks newer than it is
        body = await self._get(BALANCES, self._params(fingerprint))
        if not isinstance(body, dict):
            raise BrokerError(State.PROVIDER_ERROR, "Webull returned an unexpected balance.")
        usd = next((row for row in rows_of(body.get("account_currency_assets")) if row.get("currency") == "USD"), {})
        totals = body if body.get("total_asset_currency") in (None, "", "USD") else {}

        def stated(total, field):
            value = first(totals, total)
            return value if value is not None else first(usd, field)

        equity, today = stated("total_net_liquidation_value", "net_liquidation_value"), stated("total_day_profit_loss", "day_profit_loss")
        calls = first(totals, "open_margin_calls")
        found = Balances(
            as_of=as_of,
            equity=equity,
            start_equity=None if None in (equity, today) else equity - today,       # Webull states the day's result instead
            in_call=None if calls is None else calls != 0,
            cash=stated("total_cash_balance", "cash_balance"),
            buying_power=first(usd, "buying_power"), option_buying_power=first(usd, "option_buying_power"),
            day_trading_buying_power=first(usd, "day_buying_power"),
            settled_cash=first(usd, "settled_cash"), unsettled_cash=first(usd, "unsettled_cash"))
        return stated_balances(found, "Webull")

    async def positions(self, fingerprint: str) -> Page | None:
        rows, complete = await self._pages(POSITIONS, self._params(fingerprint), 1)
        return Page(tuple(map(_position, rows)), complete and len(rows) < POSITION_LIMIT)

    async def orders(self, fingerprint: str, since: datetime, until: datetime) -> Page:
        """Open orders of any age plus history from ``since`` to ``until``. Both lists can lag, so an order on which
        they contradict each other, or that history calls working but the open list no longer has, is read on its own,
        or reported as uncertain."""
        params = self._params(fingerprint)
        opened, open_complete = await self._pages(OPEN_ORDERS, params, OPEN_PAGES)
        history, history_complete = await self._pages(
            ORDER_HISTORY, {**params, "start_time": stamp(since), "end_time": stamp(newest(until, self._ahead))}, HISTORY_PAGES)
        _register(history + opened)
        rows, reads = [], 0
        for order in _reports(history, opened):
            row, proven = order.best()
            if not proven and order.client and reads < DETAIL_READS:
                reads += 1
                if (current := await self._detail(params, order)) and order.settles(current):
                    row, proven = current, True
            order_id = order.order_id or text(row.get("order_id"))
            rows.append(self._order({**row, "order_id": order_id, "client_order_id": order.client}, uncertain=not proven))
        return Page(tuple(rows), open_complete and history_complete, ahead=self._ahead)

    async def order(self, fingerprint: str, client_id: str) -> Order | None:
        """One order by the id it was placed with, which is Webull's own way to learn what became of a lost answer. None when
        Webull says that it has no such order, which is no proof while the request may still be on its way."""
        redaction.register(client_id, orders=True)
        try:
            body = await self._get(ORDER_DETAIL, {**self._params(fingerprint), "client_order_id": client_id})
        except _NotPresent:
            return None
        groups = [body] if isinstance(body, dict) else []
        _register(groups)
        found = [row for row, client in _rows(groups) if client == client_id and text(row.get("order_id"))]
        if len(found) != 1:
            raise BrokerError(State.PROVIDER_ERROR, "Webull returned another order than the one that was asked for.")
        return self._order({**found[0], "client_order_id": client_id}, uncertain=False)

    async def _detail(self, params: dict[str, str], order: _Reports) -> dict | None:
        try:
            body = await self._get(ORDER_DETAIL, {**params, "client_order_id": order.client})
        except BrokerError as error:
            if error.state is State.PROVIDER_ERROR:
                return None         # e.g. HTTP 417: Webull does not know the order
            raise
        groups = [body] if isinstance(body, dict) else []
        _register(groups)
        return next((row for row, client in _rows(groups) if order.matches(text(row.get("order_id")), client)), None)

    def _order(self, row: dict, *, uncertain: bool) -> Order:
        order_id = text(row.get("order_id")) or text(row.get("client_order_id"))
        quantity, status = dec(row.get("total_quantity")), text(row.get("status"))
        price = dec(row.get("filled_price"))
        price = price if price else None        # documented as zero or null before the first fill
        instrument, legs = _instrument(row)
        outcome, filled = classify(status, quantity, dec(row.get("filled_quantity")), price,
                                   is_open=(status or "").lower() in WORKING, infer_refusal=True,
                                   conflict=uncertain or unreadable(row, *AMOUNTS),
                                   whole="option" in (instrument["asset_type"], *(leg.asset_type for leg in legs)))
        side = text(row.get("position_intent")) or text(row.get("side")) or (legs[0].side if len(legs) == 1 else None)
        single = len(legs) <= 1
        ended = moment(row.get("filled_time_at")) or moment(row.get("filled_time")) if _over(row) else None    # its last fill
        return Order(
            broker_order_id=order_id, ref=self.identities.order_ref(self.provider, order_id), symbol=instrument["symbol"],
            side=side, quantity=quantity, filled=filled,
            remaining=quantity - filled if outcome == "working" and None not in (quantity, filled) else None,
            partial=0 < filled < quantity if None not in (quantity, filled) else None,
            limit_price=dec(row.get("limit_price")), stop_price=dec(row.get("stop_price")), raw_status=status,
            outcome=outcome, entered_at=moment(row.get("place_time_at")) or moment(row.get("place_time")),
            order_type=text(row.get("order_type")), average_fill_price=price, legs=() if single else legs,
            asset_type=instrument["asset_type"] if single else None, duration=text(row.get("time_in_force")),
            multiplier=instrument.get("multiplier") if single else None,
            underlying=instrument.get("underlying") if single else None, closed_at=ended,
            client_id=text(row.get("client_order_id")))


# --------------------------------------------------------------------------- login

def credentials(now: float) -> tuple[str, str, str]:
    """(app key, app secret, access token) for one request at this time in epoch seconds."""
    if settings.setting("WEBULL_LIVE_READ_ENABLED") != "1":
        raise BrokerError(State.NOT_CONFIGURED, "Webull live reading is switched off.", sent=False)
    key, secret = settings.setting("WEBULL_LIVE_APP_KEY"), settings.setting("WEBULL_LIVE_APP_SECRET")
    if not key or not secret:
        raise BrokerError(State.NOT_CONFIGURED, "Webull live access is not configured.", sent=False)
    path = token_path()
    token, expires = _read_token(path)
    if not token:       # no file: never set up, or removed. Otherwise the token is damaged or not approved yet
        raise BrokerError(State.AUTH_EXPIRED if path.exists() else State.NOT_CONFIGURED,
                          "Sign in to Webull first.", sent=False)
    redaction.register(key, secret, token)
    if expires is not None and expires <= now * 1000:
        raise BrokerError(State.AUTH_EXPIRED, "The Webull sign-in has ended. Sign in to Webull again.", sent=False)
    return key, secret, token


def token_path() -> Path:
    path = Path(settings.setting("WEBULL_LIVE_TOKEN_PATH") or DEFAULT_TOKEN_PATH)
    return path if path.is_absolute() else settings.ENV_FILE.parent / path


TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{8,2048}")      # nothing that could split or forge a header


def signed_in(now: float) -> bool:
    """Whether an approved token is saved that has not ended by its own date. Webull may still refuse it."""
    token, expires = _read_token(token_path())
    return token is not None and (expires is None or expires > now * 1000)


def _read_token(path: Path) -> tuple[str | None, int | None]:
    """(token, expiry in epoch ms or None when not stated). A missing, unreadable or unapproved token is None."""
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
        data = json.loads(path.read_text(encoding="utf-8"))
        token, status = data.get("token"), data.get("status") or "NORMAL"
        if not isinstance(token, str) or not TOKEN.fullmatch(token.strip()) or status != "NORMAL":
            return None, None
        expires = data.get("expires_at")
        return token.strip(), None if expires is None else int(expires)
    except (OSError, ValueError, TypeError, AttributeError):
        return None, None


# --------------------------------------------------------------------------- errors

class _NotPresent(BrokerError):
    """Webull has no order with the id that was asked for."""


def _says_no_such_order(response: httpx.Response) -> bool:
    """Webull's documented answer to an unknown order id, word for word: the same code also stands for a wrong account."""
    try:
        body = parse_json(response.content)
    except ValueError:
        return False
    return (isinstance(body, dict) and body.get("error_code") == "OPENAPI_PARAM_ERR"
            and (text(body.get("message")) or "").rstrip(".").lower() == "order not present")


def _broker_error(response: httpx.Response) -> BrokerError:
    status = response.status_code
    if status == 417 and _says_no_such_order(response):
        return _NotPresent(State.PROVIDER_ERROR, "Webull does not have this order.", http_status=417)
    if status == 401:
        return BrokerError(State.AUTH_EXPIRED, "Webull needs a newly approved access token."
                           if b"x-access-token" in response.content[:8192].lower() else
                           "Webull rejected the live app key, its signature or the token.", http_status=401)
    if status == 403:
        return BrokerError(State.PERMISSION_UNAVAILABLE, "Webull denied access. Check that the live app key has the "
                           "Trading permission for this account.", http_status=403)
    if status == 429:
        return BrokerError(State.RATE_LIMITED, "The Webull request limit was reached.", http_status=429)
    return BrokerError(State.PROVIDER_ERROR, f"Webull could not answer ({status}).", http_status=status)


# --------------------------------------------------------------------------- parsing

def _next_key(body: dict) -> str | None:
    key = body.get("pagination_key")
    return str(key) if isinstance(key, (str, int)) and not isinstance(key, bool) and str(key) else None


def _account_type(row: dict) -> str:
    if str(row.get("account_class") or "").upper().endswith("_IRA"):
        return "ira"
    kind = str(row.get("account_type") or "").lower()
    return kind if kind in ("cash", "margin") else "unknown"


def _over(row: dict) -> bool:
    return str(row.get("status") or "").lower() in TERMINAL


def _filled(row: dict) -> Decimal:
    """The executed quantity a report claims, for comparing reports. FILLED without one claims the whole order."""
    filled = dec(row.get("filled_quantity"))
    if filled is None and str(row.get("status") or "").lower() == "filled":
        filled = dec(row.get("total_quantity"))
    return filled if filled is not None else Decimal(0)


def _register(groups: list[dict]) -> None:
    """Every id in a list of order groups, before any of them is put in a request."""
    for group in groups:
        for row in (group, *rows_of(group.get("orders"))):
            redaction.register(*(text(row.get(name)) for name in (
                "order_id", "client_order_id", "client_combo_order_id", "combo_order_id")), orders=True)


def _rows(groups: list[dict]) -> list[tuple[dict, str | None]]:
    """(order, client order id) for every order in Webull's order groups. The id of a group stands in for a missing one
    unless that would make two of its orders look like the same one."""
    out = []
    for group in groups:
        rows = rows_of(group.get("orders")) or [group]
        for row in rows:
            shared = text(group.get("client_order_id")) if len(rows) == 1 or row.get("order_id") else None
            out.append((row, text(row.get("client_order_id")) or shared))
    return out


@dataclass
class _Reports:
    """What the open list and history say about one order. An executed quantity only ever grows."""
    order_id: str | None
    client: str | None
    history: list[dict] = field(default_factory=list)
    opened: list[dict] = field(default_factory=list)

    def matches(self, order_id: str | None, client: str | None) -> bool:
        """An order id decides; the client id does only while one side has no order id yet."""
        if order_id and self.order_id:
            return order_id == self.order_id
        return client is not None and client == self.client

    def best(self) -> tuple[dict, bool]:
        """(the report to use, whether it can be believed). An unreadable or impossible amount in any report means that
        none of them is."""
        every = self.history + self.opened
        over = [row for row in every if _over(row)]
        # The open list wins a tie; an order it no longer has may be over by now.
        row = over[0] if over else max(self.opened + self.history, key=_filled)
        endings = {(str(one["status"]).lower(), _filled(one)) for one in over}
        readable = not any(unreadable(one, *AMOUNTS) or _filled(one) < 0 for one in every)
        return row, readable and self._covers(row) and (len(endings) == 1 if over else bool(self.opened))

    def settles(self, row: dict) -> bool:
        """Whether this later report of the order alone agrees with what the lists already proved. It replaces amounts
        that were unreadable there."""
        return self._covers(row) and (_over(row) or not any(map(_over, self.history + self.opened)))

    def _covers(self, row: dict) -> bool:
        """No other report shows more executed, or an execution price where this one has no execution."""
        every = self.history + self.opened
        priced = any((dec(one.get("filled_price")) or 0) > 0 for one in every)
        return _filled(row) >= max(map(_filled, every)) and (_filled(row) > 0 or not priced)


def _reports(history: list[dict], opened: list[dict]) -> list[_Reports]:
    found: list[_Reports] = []
    by_order: dict[str, _Reports] = {}
    by_client: dict[str, list[_Reports]] = {}
    for name, groups in (("history", history), ("opened", opened)):
        for row, client in _rows(groups):
            order_id = text(row.get("order_id"))
            order = by_order.get(order_id) if order_id else None
            if order is None:
                same = [one for one in by_client.get(client, ()) if one.matches(order_id, client)]
                order = same[0] if len(same) == 1 else None
            if order is None:
                order = _Reports(order_id, client)
                found.append(order)
                if client:
                    by_client.setdefault(client, []).append(order)
            order.order_id = order.order_id or order_id
            if order_id:
                by_order[order_id] = order
            getattr(order, name).append(row)
    return found


def _leg(row: dict) -> Leg:
    symbol, kind = text(row.get("symbol")), (text(row.get("option_type")) or "").upper()
    common = dict(side=text(row.get("side")), quantity=dec(row.get("quantity")))
    if kind not in ("CALL", "PUT"):
        return Leg(symbol=symbol, asset_type="equity", **common)
    expiry = day(row.get("option_expire_date"))
    strike = first(row, "option_exercise_price", "strike_price")
    fields = option_fields(symbol)
    if fields is None:      # symbol is the underlying; the contract is spelled out in the other fields
        code = symbol
        if symbol and expiry and strike is not None and strike * 1000 % 1 == 0:
            code = f"{symbol.upper()}{expiry:%y%m%d}{kind[0]}{int(strike * 1000):08d}"
        fields = dict(symbol=code, underlying=symbol, expiry=expiry, strike=strike, option_type=kind)
    return Leg(asset_type="option", multiplier=dec(row.get("option_contract_multiplier")), **fields, **common)


def _instrument(row: dict) -> tuple[dict, tuple[Leg, ...]]:
    """(symbol, asset type and option fields of a position or order, its legs). Option fields are set for one leg only;
    a strategy keeps the underlying as its symbol and lists its legs."""
    legs = tuple(map(_leg, rows_of(row.get("legs"))))
    symbol = text(row.get("option_symbol")) or text(row.get("symbol"))
    asset = (text(row.get("instrument_type")) or ("option" if row.get("option_symbol") else "unknown")).lower()
    asset = "equity" if asset == "stock" else asset         # the documentation uses both words
    if asset != "option" or len(legs) > 1:
        return dict(symbol=symbol, asset_type=asset), legs
    if legs and legs[0].asset_type == "option":
        leg = legs[0]
        return dict(symbol=leg.symbol or symbol, asset_type=asset, underlying=leg.underlying, expiry=leg.expiry,
                    strike=leg.strike, option_type=leg.option_type, multiplier=leg.multiplier), legs
    return {"symbol": symbol, **(option_fields(symbol) or {}), "asset_type": asset}, legs


def _position(row: dict) -> Position:
    instrument, legs = _instrument(row)
    quantity, last, asset = dec(row.get("quantity")), dec(row.get("last_price")), instrument["asset_type"]
    value = dec(row.get("market_value"))        # not documented; used if Webull sends it
    units = {"equity": 1, "crypto": 1, "option": instrument.get("multiplier")}.get(asset)
    estimate = value is None and None not in (quantity, last, units)
    return Position(
        **instrument, long_quantity=None if quantity is None else max(quantity, Decimal(0)),
        short_quantity=None if quantity is None else max(-quantity, Decimal(0)), average_price=dec(row.get("cost_price")),
        market_value=quantity * last * units if estimate else value, market_value_estimated=estimate,
        open_pnl=dec(row.get("unrealized_profit_loss")), legs=legs if len(legs) > 1 else ())
