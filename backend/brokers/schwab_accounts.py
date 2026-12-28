"""Schwab accounts, balances, positions and orders, read-only.

Uses the app's one ``SchwabClient``: its login, token refresh, GET-only fence and shared 120/min limit. The field names
come from unofficial sources (docs: R0 broker research), so everything is optional and an absent field stays unknown.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import re
import time
from urllib.parse import quote

from ..schwab import SchwabClient, SchwabError, get_client
from .base import (TERMINAL, Balances, BrokerAccount, BrokerError, Capabilities, ConnectionState as State, Fill, Leg,
                   Order, Page, Position, classify, clock_ahead, dec, first, moment, newest, option_fields, parse_json, rows_of,
                   stamp, stated_balances, text, unreadable)
from . import redaction
from .identity import Identities, mask

ACCOUNTS = "/trader/v1/accounts"
ACCOUNT_NUMBERS = ACCOUNTS + "/accountNumbers"
ORDER_WINDOW = timedelta(days=59)       # one source allows at most 60 days per request
ORDER_HISTORY_TTL = timedelta(minutes=5)
MAX_ORDERS = 3000                       # the documented default page; a full page may hide more
REUSE_SECONDS = 5.0                     # balances and positions of one snapshot come from one response
HOLDING_VALUES = ("longMarketValue", "shortMarketValue", "longOptionMarketValue", "shortOptionMarketValue", "mutualFundValue",
                  "bondValue", "moneyMarketFund")
OPEN = re.compile(r"accepted|queued|working|new|unknown|(awaiting|pending)_\w+")     # not terminal


@dataclass(frozen=True)
class _OrderHistory:
    path: str
    since: datetime
    read_at: datetime
    page: Page


class SchwabAccounts:
    provider = "schwab"
    order_days = 180    # Schwab filters by entry time, so use the full GTC duration across several API windows

    def __init__(self, identities: Identities, client: SchwabClient | None = None):
        self.identities = identities
        self._client = client
        self._recent: dict[str, tuple[float, datetime, dict]] = {}      # fingerprint -> (monotonic, as of, payload)
        self._types: dict[str, str] = {}        # fingerprint -> account type
        self._order_history: dict[str, _OrderHistory] = {}
        self._ahead: timedelta | None = None    # see ``Page.ahead``, of the last answer
        redaction.guard_http_logs()

    @property
    def client(self) -> SchwabClient:
        return self._client or get_client()

    def drop_cached(self) -> None:
        self._recent, self._types = {}, {}

    def refresh_order_windows(self, fingerprints=None) -> None:
        if fingerprints is None:
            self._order_history.clear()
        else:
            for fingerprint in fingerprints:
                self._order_history.pop(fingerprint, None)

    @staticmethod
    def older_order(order: Order, until: datetime) -> bool:
        return order.entered_at is None or order.entered_at <= until - ORDER_WINDOW + ORDER_HISTORY_TTL

    def login_stamp(self) -> str | None:
        return None         # the shared client looks after its own login

    async def aclose(self) -> None:
        """The shared client belongs to market data and stays open."""

    def capabilities(self, fingerprint: str) -> Capabilities:
        return Capabilities(fills="executions", settled_cash=True, positions_day_pnl=True)

    # ----- requests

    def _login(self) -> None:
        state = self.client.state()
        if state == "unconfigured":
            raise BrokerError(State.NOT_CONFIGURED, "Schwab is not configured.", sent=False)
        if state in ("needs_login", "expired"):
            raise BrokerError(State.AUTH_EXPIRED, "Schwab needs a new browser login.", sent=False)
        self._register_tokens()

    def _register_tokens(self) -> None:
        """The login's tokens are in a file, not in a setting, so redaction learns them here."""
        redaction.register(*self.client._secrets())

    async def _get(self, path: str, params: dict | None = None, *, retry: bool = True):
        self._login()
        try:
            response = await self.client.request("GET", path, params=params)
        except SchwabError as error:
            status = _http_status(error)
            if status == 401 and retry and self.client.state() in ("ok", "expiring"):
                return await self._get(path, params, retry=False)       # the client refreshes its token on this one
            raise _broker_error(status) from None
        finally:
            self._register_tokens()     # the client may have renewed them
        self._ahead = _ahead(response)
        try:
            return parse_json(response.content)
        except ValueError:
            raise BrokerError(State.PROVIDER_ERROR, "Schwab returned an unreadable response.") from None

    async def _list(self, path: str, params: dict | None = None) -> list[dict]:
        body = await self._get(path, params)
        if not isinstance(body, list) or not all(isinstance(row, dict) for row in body):
            raise BrokerError(State.PROVIDER_ERROR, "Schwab returned an unexpected list.")
        return body

    def _path(self, fingerprint: str, suffix: str = "") -> str:
        hashed = (self.identities.resolve(self.provider, fingerprint) or {}).get("hash")
        if not hashed:
            raise BrokerError(State.PROVIDER_ERROR, "Schwab gave no usable hash for this account.", sent=False)
        return f"{ACCOUNTS}/{quote(hashed, safe='')}{suffix}"

    # ----- reads

    async def accounts(self) -> tuple[BrokerAccount, ...]:
        hashes: dict[str, str | None] = {}
        for row in await self._list(ACCOUNT_NUMBERS):
            number, hashed = text(row.get("accountNumber")), text(row.get("hashValue"))
            if number is None:
                raise BrokerError(State.PROVIDER_ERROR, "Schwab listed an account without a number.")
            hashes[number] = hashed if hashed and re.fullmatch(r"[A-Za-z0-9_=-]+", hashed) else None
        numbers, self._recent = list(hashes), {}        # a new refresh starts here: it reads each account again
        fingerprints = self.identities.remember(self.provider, [
            {"id": number, "number": number, "hash": hashes[number]} for number in numbers])
        return tuple(self.describe(BrokerAccount(self.provider, fingerprint, mask(number)))
                     for fingerprint, number in zip(fingerprints, numbers))

    def describe(self, account: BrokerAccount) -> BrokerAccount:
        """Schwab states the account type only together with the balances."""
        return replace(account, account_type=self._types.get(account.fingerprint, "unknown"))

    async def _payload(self, fingerprint: str) -> tuple[datetime, dict]:
        recent = self._recent.get(fingerprint)
        if recent and time.monotonic() - recent[0] < REUSE_SECONDS:
            return recent[1], recent[2]
        as_of = datetime.now(UTC)       # before the request, so the data never looks newer than it is
        body = await self._get(self._path(fingerprint), {"fields": "positions"})
        if not isinstance(body, dict):
            raise BrokerError(State.PROVIDER_ERROR, "Schwab returned an unexpected account.")
        self._recent[fingerprint] = (time.monotonic(), as_of, body)
        self._types[fingerprint] = _account_type(body)
        return as_of, body

    async def balances(self, fingerprint: str) -> Balances:
        as_of, body = await self._payload(fingerprint)
        now, opening = (_dict(_account(body).get(name)) for name in ("currentBalances", "initialBalances"))
        calls = [first(now, name) for name in ("maintenanceCall", "regTCall", "cashCall")]
        stated = [now.get("isInCall")] if isinstance(now.get("isInCall"), bool) else []
        stated += [amount != 0 for amount in calls if amount is not None]
        closing_only = _account(body).get("isClosingOnlyRestricted")
        # initialBalances are the start of the day, so they never stand in for a missing current value.
        found = Balances(
            as_of=as_of,
            equity=next((value for value in (
                first(now, "liquidationValue"),
                first(_dict(body.get("aggregatedBalance")), "currentLiquidationValue", "liquidationValue"),
                first(now, "accountValue", "equity")) if value is not None), None),
            cash=first(now, "cashBalance", "totalCash"),
            buying_power=first(now, "buyingPower", "cashAvailableForTrading"),
            option_buying_power=first(now, "optionBuyingPower"),
            day_trading_buying_power=first(now, "dayTradingBuyingPower"),
            settled_cash=_settled(now),
            unsettled_cash=first(now, "unsettledCash"),
            start_equity=first(opening, "liquidationValue", "accountValue"),
            in_call=any(stated) if stated else None,
            closing_only=closing_only if isinstance(closing_only, bool) else None)
        return stated_balances(found, "Schwab")

    async def positions(self, fingerprint: str) -> Page | None:
        """Schwab leaves the list out for an account without positions (measured at Gate D-RO). That is an empty list only
        when every value of a holding is stated as zero, else None: not known."""
        as_of, body = await self._payload(fingerprint)
        rows = _account(body).get("positions")
        if rows is None:
            now = _dict(_account(body).get("currentBalances"))
            values = {*HOLDING_VALUES, *(name for name in now if name.endswith(("MarketValue", "StockValue")))}
            return Page((), as_of=as_of) if all(first(now, name) == 0 for name in values) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise BrokerError(State.PROVIDER_ERROR, "Schwab returned unexpected positions.")
        return Page(tuple(map(_position, rows)), as_of=as_of)

    async def orders(self, fingerprint: str, since: datetime, until: datetime) -> Page:
        path = self._path(fingerprint, "/orders")
        boundary = max(since, until - ORDER_WINDOW)
        if boundary == since:
            return await self._order_pages(path, since, until, include_future=True)
        history = self._order_history.get(fingerprint)
        if (history is None or history.path != path or history.since > since
                or not timedelta(0) <= until - history.read_at < ORDER_HISTORY_TTL):
            # The overlap keeps the 59-day moving window contiguous throughout the cache lifetime.
            try:
                old = await self._order_pages(path, since, boundary + ORDER_HISTORY_TTL)
            except BrokerError as error:
                if error.http_status != 400:
                    raise
                old = Page((), complete=False, warning="Schwab refused the older order windows. Only the recent 59 days are shown.")
            history = _OrderHistory(path, since, until, old)
            self._order_history[fingerprint] = history
        recent = await self._order_pages(path, boundary, until, include_future=True)
        recent_ids = {order.broker_order_id for order in recent.rows if order.broker_order_id}
        old_rows = [order for order in history.page.rows if order.broker_order_id not in recent_ids
                    and (order.entered_at is None or since <= order.entered_at < boundary)]
        return Page(tuple(old_rows) + recent.rows, history.page.complete and recent.complete, ahead=recent.ahead,
                    warning=history.page.warning)

    async def reviewed_order(self, fingerprint: str, order_id: str, entered_at: datetime) -> Order | None:
        """Read one order in its entry-time window and update its historical cache entry."""
        slop = timedelta(seconds=3)
        page = await self._order_pages(self._path(fingerprint, "/orders"), entered_at - slop, entered_at + slop)
        found = next((order for order in page.rows if order.broker_order_id == order_id), None)
        if found and (history := self._order_history.get(fingerprint)):
            rows = tuple(found if order.broker_order_id == order_id else order for order in history.page.rows)
            self._order_history[fingerprint] = replace(history, page=replace(history.page, rows=rows))
        return found

    async def _order_pages(self, path, since, until, *, include_future=False) -> Page:
        found, complete = {}, True
        start, last = since, newest(until, self._ahead) if include_future else until
        while start < last:
            end = min(start + ORDER_WINDOW, until if start < until else last)
            try:
                rows = await self._list(path, {"fromEnteredTime": stamp(start), "toEnteredTime": stamp(end),
                                               "maxResults": str(MAX_ORDERS)})
            except BrokerError as error:
                if start < until or error.http_status != 400:
                    raise
                rows, complete = [], False      # it was never tried whether Schwab takes an end that is later than now
            complete = complete and len(rows) < MAX_ORDERS
            for row, group in _flatten(rows):
                order_id = text(row.get("orderId"))
                found[order_id or object()] = self._order(row, order_id, group)     # windows share their boundary
            start = end
        return Page(tuple(found.values()), complete, ahead=self._ahead)

    def _order(self, row: dict, order_id: str | None, group: str | None = None) -> Order:
        legs = tuple(map(_leg, rows_of(row.get("orderLegCollection"))))
        quantity, stated = dec(row.get("quantity")), dec(row.get("filledQuantity"))
        fills, executed, consistent = _executions(row, quantity)
        status, remaining = text(row.get("status")), dec(row.get("remainingQuantity"))
        average = _average(fills) if len(legs) == 1 and consistent else None
        done = stated if stated is not None else executed
        conflict = (not consistent or unreadable(row, "quantity", "filledQuantity", "remainingQuantity")
                    or None not in (stated, executed) and stated != executed
                    or remaining is not None and not _adds_up(status, quantity, done, remaining))
        outcome, filled = classify(status, quantity, done, average, is_open=bool(OPEN.fullmatch((status or "").lower())),
                                   conflict=conflict, whole=any(leg.asset_type == "option" for leg in legs))
        partial = None
        if filled is not None and (quantity or remaining is not None):
            partial = 0 < filled < quantity if quantity else filled > 0 and remaining > 0
        underlyings = {leg.underlying or leg.symbol for leg in legs}
        return Order(
            broker_order_id=order_id, ref=self.identities.order_ref(self.provider, order_id),
            symbol=legs[0].symbol if len(legs) == 1 else next(iter(underlyings)) if len(underlyings) == 1 else None,
            side=legs[0].side if len(legs) == 1 else None, quantity=quantity, filled=filled,
            remaining=remaining, partial=partial,
            limit_price=dec(row.get("price")),
            stop_price=dec(row.get("stopPrice")), raw_status=status, outcome=outcome,
            entered_at=moment(row.get("enteredTime")), order_type=text(row.get("orderType")),
            average_fill_price=average, fills=fills, legs=legs if len(legs) > 1 else (),
            asset_type=legs[0].asset_type if len(legs) == 1 else None, duration=text(row.get("duration")),
            multiplier=legs[0].multiplier if len(legs) == 1 else None, underlying=legs[0].underlying if len(legs) == 1 else None,
            closed_at=moment(row.get("closeTime")), group=self.identities.order_ref(self.provider, group))


# --------------------------------------------------------------------------- errors

def _http_status(error: SchwabError) -> int:
    """SchwabError keeps the broker's status only in its fixed message texts (tests pin them to the real client)."""
    message = str(error)
    if found := re.search(r"request failed \((\d{3})\)", message):
        return int(found[1])
    return 401 if "rejected the access token" in message else error.status


def _broker_error(status: int) -> BrokerError:
    if status == 401:
        return BrokerError(State.AUTH_EXPIRED, "Schwab rejected the login. Log in to Schwab again.", http_status=401)
    if status == 403:
        return BrokerError(State.PERMISSION_UNAVAILABLE, "Schwab denied account access. Check that the app has Accounts "
                           "and Trading and that this account was shared at login.", http_status=403)
    if status == 429:
        return BrokerError(State.RATE_LIMITED, "The Schwab request limit was reached.", http_status=429)
    return BrokerError(State.PROVIDER_ERROR, f"Schwab could not answer ({status}).", http_status=status)


def _ahead(response) -> timedelta | None:
    return clock_ahead(response, datetime.now(UTC))


# --------------------------------------------------------------------------- parsing

def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _account(body: dict) -> dict:
    return _dict(body.get("securitiesAccount")) or body


def _settled(now: dict) -> Decimal | None:
    """What a cash account can spend without waiting for a sale to settle. Schwab has no field with that name, so this is the
    least of every number that bounds it, and unknown when one of them is missing."""
    cash, unsettled = [first(now, name) for name in ("cashBalance", "totalCash")], first(now, "unsettledCash")
    stated = [*cash, first(now, "cashAvailableForTrading"), first(now, "cashAvailableForWithdrawal")]
    return None if None in (*stated, unsettled) else max(min(*stated, min(cash) - unsettled), Decimal(0))


def _account_type(body: dict) -> str:
    kind = str(_account(body).get("type") or "").lower()
    return kind if kind in ("cash", "margin") else "unknown"


def _instrument(row: dict) -> dict:
    """Leg/Position fields of a Schwab ``instrument``."""
    raw = _dict(row.get("instrument"))
    asset = (text(raw.get("assetType")) or text(row.get("orderLegType")) or "unknown").lower()
    symbol = text(raw.get("symbol"))
    if asset != "option":
        return dict(symbol=symbol, asset_type=asset)
    fields = option_fields(symbol) or dict(symbol=symbol, option_type=text(raw.get("putCall")))
    return {**fields, "asset_type": asset, "underlying": text(raw.get("underlyingSymbol")) or fields.get("underlying"),
            "multiplier": dec(raw.get("optionMultiplier"))}


def _position(row: dict) -> Position:
    long, short = dec(row.get("longQuantity")), dec(row.get("shortQuantity"))
    sides = [dec(row.get(name)) for name, held in (("longOpenProfitLoss", long), ("shortOpenProfitLoss", short)) if held]
    return Position(
        **_instrument(row), long_quantity=long, short_quantity=short, average_price=dec(row.get("averagePrice")),
        market_value=dec(row.get("marketValue")), day_pnl=dec(row.get("currentDayProfitLoss")),
        open_pnl=sum(sides) if sides and None not in sides else None)


def _leg(row: dict) -> Leg:
    return Leg(**_instrument(row), side=text(row.get("instruction")), quantity=dec(row.get("quantity")))


def _flatten(rows: list[dict], depth: int = 0, group: str | None = None):
    """(order, group) of everything that trades something, including the children of OCO and TRIGGER groups (a resting stop
    is one). The orders of an OCO group share the id of its first one."""
    for row in rows:
        children = rows_of(row.get("childOrderStrategies"))
        if rows_of(row.get("orderLegCollection")) or not children:
            yield row, group
        if depth < 5:
            oco = text(row.get("orderStrategyType")) == "OCO"
            yield from _flatten(children, depth + 1, next(filter(None, (text(c.get("orderId")) for c in children)), None) if oco else None)


def _adds_up(status: str | None, quantity: Decimal | None, filled: Decimal | None, remaining: Decimal) -> bool:
    """Whether ``remainingQuantity`` agrees with the rest. 0 on an order that ended early is read as "nothing is open any
    more", which says nothing about what was filled."""
    status = (status or "").lower()
    if remaining < 0 or (status == "filled" and remaining > 0):
        return False
    if remaining == 0 and status in TERMINAL and status != "filled":
        return True
    return None in (quantity, filled) or filled + remaining == quantity


def _executions(row: dict, quantity: Decimal | None) -> tuple[tuple[Fill, ...], Decimal | None, bool]:
    """(listed executions, the order units they prove, whether they can be believed).

    Executions are totalled per ``legId``: a spread of 2 units lists 2 contracts on each leg, not 4 units. The units are
    None when nothing is listed. An execution without a positive quantity, legs that cannot be told apart or have no
    stated ratio, legs that prove different amounts, an execution of a leg the order does not have and an unknown kind of
    execution are not believed: something was executed, but not how much."""
    legs = [(str(leg.get("legId")), leg) for leg in rows_of(row.get("orderLegCollection"))]
    by_id, fills, per_leg = dict(legs), [], {}
    activities = row.get("orderActivityCollection")
    readable = _all_rows(activities) or activities is None
    for activity in rows_of(activities):
        if str(activity.get("activityType")).upper() != "EXECUTION":
            continue
        executions = activity.get("executionLegs")
        fill = activity.get("executionType") is None or str(activity["executionType"]).upper() == "FILL"
        readable = readable and fill and _all_rows(executions) and bool(executions)
        for execution in rows_of(executions):
            leg_id, amount = str(execution.get("legId")), dec(execution.get("quantity"))
            fills.append(Fill(amount, dec(execution.get("price")), moment(execution.get("time")),
                              _instrument(by_id[leg_id])["symbol"] if leg_id in by_id else None))
            per_leg.setdefault(leg_id, []).append(amount)
    if not readable:
        return tuple(fills), None, False
    if not fills:
        return (), None, True
    if (any(amount is None or amount <= 0 for amounts in per_leg.values() for amount in amounts)
            or not per_leg.keys() <= by_id.keys() or len(by_id) != len(legs) or (len(legs) > 1 and "None" in by_id)):
        return tuple(fills), None, False
    units = set()
    for leg_id, leg in legs:
        done, size = sum(per_leg.get(leg_id, []), Decimal(0)), dec(leg.get("quantity"))
        if len(legs) > 1:
            if not (size and size > 0 and quantity and quantity > 0):
                return tuple(fills), None, False        # the ratio of this leg is not stated
            done = done * quantity / size
        units.add(done)
    return (tuple(fills), units.pop(), True) if len(units) == 1 else (tuple(fills), None, False)


def _all_rows(value) -> bool:
    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def _average(fills: tuple[Fill, ...]) -> Decimal | None:
    if not fills or any(fill.quantity is None or fill.price is None for fill in fills):
        return None
    total = sum(fill.quantity for fill in fills)
    return sum(fill.quantity * fill.price for fill in fills) / total if total else None
