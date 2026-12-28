"""Types shared by the read-only brokerage adapters.

Money and quantities are ``Decimal``. A value the broker did not state stays ``None``: it is never shown as zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from enum import StrEnum
import json
import re
from typing import Protocol

from .redaction import redact


class ConnectionState(StrEnum):
    NOT_CONFIGURED = "not_configured"
    CONNECTED = "connected"
    CONNECTED_EMPTY = "connected_empty"     # a success: the account holds no cash and no positions
    PERMISSION_UNAVAILABLE = "permission_unavailable"
    AUTH_EXPIRED = "auth_expired"
    RATE_LIMITED = "rate_limited"
    PROVIDER_ERROR = "provider_error"


class BrokerError(Exception):
    """A failed read. The message is ours, never the broker's text, and is redacted anyway. ``sent`` is False when the
    problem was found locally, before any request."""

    def __init__(self, state: ConnectionState, message: str, *, http_status: int | None = None, sent: bool = True):
        super().__init__(redact(message))
        self.state, self.http_status, self.sent = state, http_status, sent


@dataclass(frozen=True)
class BrokerAccount:
    provider: str
    fingerprint: str
    mask: str                           # "••1234"
    account_type: str = "unknown"       # cash, margin, ira or unknown
    options_level: str | None = None


@dataclass(frozen=True)
class Balances:
    as_of: datetime
    equity: Decimal | None = None
    cash: Decimal | None = None
    buying_power: Decimal | None = None
    option_buying_power: Decimal | None = None
    day_trading_buying_power: Decimal | None = None
    settled_cash: Decimal | None = None
    unsettled_cash: Decimal | None = None
    start_equity: Decimal | None = None     # equity at the start of the trading day
    in_call: bool | None = None             # an open margin or cash call
    closing_only: bool | None = None        # the broker allows closing orders only


def stated_balances(balances: Balances, broker: str) -> Balances:
    """The same balances, or an error when the response had none at all: that is a broken answer, not an unknown value."""
    if all(getattr(balances, item.name) is None for item in fields(balances) if item.name != "as_of"):
        raise BrokerError(ConnectionState.PROVIDER_ERROR, f"{broker} stated no balance.")
    return balances


@dataclass(frozen=True)
class Leg:
    symbol: str | None = None
    asset_type: str = "unknown"
    side: str | None = None
    quantity: Decimal | None = None
    underlying: str | None = None
    expiry: date | None = None
    strike: Decimal | None = None
    option_type: str | None = None      # CALL or PUT
    multiplier: Decimal | None = None


@dataclass(frozen=True)
class Position:
    symbol: str | None
    asset_type: str                     # equity, option, ... as the broker names it, in lower case
    underlying: str | None = None
    expiry: date | None = None
    strike: Decimal | None = None
    option_type: str | None = None
    multiplier: Decimal | None = None
    long_quantity: Decimal | None = None
    short_quantity: Decimal | None = None
    average_price: Decimal | None = None
    market_value: Decimal | None = None
    market_value_estimated: bool = False    # quantity x last price x multiplier, where the broker states no value
    day_pnl: Decimal | None = None
    open_pnl: Decimal | None = None
    legs: tuple[Leg, ...] = ()          # only for a position the broker reports as a multi-leg strategy


@dataclass(frozen=True)
class Fill:
    quantity: Decimal | None
    price: Decimal | None
    time: datetime | None
    symbol: str | None = None


@dataclass(frozen=True)
class Order:
    broker_order_id: str | None = field(repr=False)     # memory only: never stored, logged or returned by a route
    ref: str | None                     # keyed fingerprint of the broker's id
    symbol: str | None
    side: str | None
    quantity: Decimal | None
    filled: Decimal | None
    remaining: Decimal | None
    limit_price: Decimal | None
    stop_price: Decimal | None
    raw_status: str | None
    outcome: str                        # working, known, refused or uncertain (see classify)
    entered_at: datetime | None
    order_type: str | None = None
    partial: bool | None = None         # something filled and something left, whatever the status says
    average_fill_price: Decimal | None = None
    fills: tuple[Fill, ...] = ()        # single executions, only where the broker lists them
    legs: tuple[Leg, ...] = ()
    asset_type: str | None = None       # of a single-leg order
    duration: str | None = None
    multiplier: Decimal | None = None   # of a single-leg option order, where the broker states it
    underlying: str | None = None       # of a single-leg option order, as the broker names it
    closed_at: datetime | None = None   # when the order was over, so no fill of it is later
    group: str | None = None            # shared by the orders of one OCO group, of which only one can fill
    client_id: str | None = field(default=None, repr=False)     # memory only: the id the broker was given with the order


@dataclass(frozen=True)
class Page:
    """Rows of a list read. ``complete`` is False when the broker holds more than was read. ``as_of`` is set when the
    rows come from a response that was read earlier for something else. ``ahead``: how far our clock was ahead of the
    broker's in this read (negative: behind), as far as that is certain. None when the answer does not say."""
    rows: tuple
    complete: bool = True
    as_of: datetime | None = None
    ahead: timedelta | None = None
    warning: str = ""


@dataclass(frozen=True)
class Capabilities:
    fills: str                          # "executions" (one by one) or "aggregate" (quantity and average price)
    settled_cash: bool
    positions_day_pnl: bool
    trading: bool = False               # this layer is read-only


class BrokerAdapter(Protocol):
    provider: str
    order_days: int                     # how far back a snapshot reads orders

    # Every account of the login, to find the linked ones by fingerprint: numbers only, no account data. The other reads
    # work only for an account that was listed since the start (or the last ``forget``) and never list by themselves.
    async def accounts(self) -> tuple[BrokerAccount, ...]: ...
    def describe(self, account: BrokerAccount) -> BrokerAccount: ...    # with what the reads since told about it
    async def balances(self, fingerprint: str) -> Balances: ...
    async def positions(self, fingerprint: str) -> Page | None: ...     # None: the broker did not state positions
    async def orders(self, fingerprint: str, since: datetime, until: datetime) -> Page: ...
    def capabilities(self, fingerprint: str) -> Capabilities: ...
    def login_stamp(self) -> str | None: ...    # changes when the credentials do; None without usable ones, or unknown
    def drop_cached(self) -> None: ...  # forget any response kept in memory
    async def aclose(self) -> None: ...


# --------------------------------------------------------------------------- parsing (every field is optional)

def parse_json(content: bytes):
    """JSON with exact decimals. NaN and Infinity become None."""
    return json.loads(content, parse_float=Decimal, parse_constant=lambda _name: None)


def dec(value) -> Decimal | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        out = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return out if out.is_finite() and abs(out.adjusted()) <= 18 else None


def text(value) -> str | None:
    return (str(value).strip()[:80] or None) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def first(row: dict, *keys) -> Decimal | None:
    """The first of these fields that holds a number."""
    return next((value for value in (dec(row.get(key)) for key in keys) if value is not None), None)


def unreadable(row: dict, *keys) -> bool:
    """Whether one of these fields holds something that is not a number, which is not the same as holding nothing."""
    return any(row.get(key) not in (None, "") and dec(row.get(key)) is None for key in keys)


def rows_of(value) -> list[dict]:
    """A nested list field: its objects, or nothing when it is absent or malformed."""
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def moment(value) -> datetime | None:
    """ISO 8601 with an offset, or epoch milliseconds. A time without an offset is unknown rather than guessed."""
    raw = text(value)
    try:
        if raw and raw.isdecimal():
            return datetime.fromtimestamp(int(raw) / 1000, UTC) if len(raw) == 13 else None
        out = datetime.fromisoformat(raw) if raw else None
        return out.astimezone(UTC) if out is not None and out.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def stamp(value: datetime) -> str:
    """The query format both brokers document: yyyy-MM-dd'T'HH:mm:ss.SSSZ in UTC."""
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_OSI = re.compile(r"([A-Z][A-Z0-9./]{0,5}?)\s*(\d{6})([CP])(\d{8})")


def option_fields(symbol: str | None) -> dict | None:
    """An OSI option symbol as Leg/Position fields, with the repo's compact symbol; None for anything else."""
    match = _OSI.fullmatch((symbol or "").strip().upper())
    if not match:
        return None
    root, expiry, side, strike = match.groups()
    try:
        expires = datetime.strptime(expiry, "%y%m%d").date()
    except ValueError:
        return None
    return dict(symbol="".join(match.groups()), underlying=root, expiry=expires, strike=Decimal(strike) / 1000,
                option_type="CALL" if side == "C" else "PUT")


def clock_ahead(response, received: datetime) -> timedelta | None:
    """How far our clock is ahead of the broker's (``Page.ahead``), by an answer that arrived at this time. A broker writes
    its time as whole seconds at some moment of the request. Only what neither explains is counted."""
    try:
        since = received - parsedate_to_datetime(response.headers.get("Date", ""))
    except (ValueError, TypeError, OverflowError):      # no date, no zone or no such day
        return None
    return max(since - response.elapsed - timedelta(seconds=1), timedelta(0)) + min(since, timedelta(0))


def newest(until: datetime, ahead: timedelta | None) -> datetime:
    """The end to ask an order list for. While our clock is behind the broker's (``Page.ahead``), or may be, orders there are
    from what is still the future here, and a list that ends at our own now leaves them out without a word."""
    return until if ahead is not None and ahead >= timedelta(0) else until + timedelta(days=1)


# --------------------------------------------------------------------------- order outcome

TERMINAL = frozenset({"filled", "cancelled", "canceled", "rejected", "expired", "failed", "replaced"})


def classify(status: str | None, quantity=None, filled=None, price=None, *, is_open=False, infer_refusal=False,
             conflict=False, whole=False) -> tuple[str, Decimal | None]:
    """(outcome, executed quantity) of one order report, by the rule of ``venues.order_outcome`` (a parity test pins it),
    except that a report which contradicts itself never states a quantity:

    working    the order is not over.
    known      it is over and the broker stated the executed quantity. FILLED states the whole order.
    refused    REJECTED or FAILED with no quantity and no execution price, where the broker reports refusals that way
               (``infer_refusal``): it never executed.
    uncertain  it is over in any other way, its status is neither terminal nor one the broker documents as open
               (``is_open``), or the report contradicts itself: ``conflict``, an impossible executed quantity, more than
               the order, FILLED with less than the order or with nothing, or an execution price without an execution.

    ``whole`` is for option contracts, which cannot be split. Shares and coins fill in fractions, also on an order for a
    whole number of them."""
    status = (status or "").lower()
    price = price if price is not None and price > 0 else None
    total = quantity if quantity is not None and quantity > 0 else None
    conflict = conflict or whole and any(value is not None and value % 1 != 0 for value in (total, filled))
    if filled is not None:
        conflict = (conflict or filled < 0 or filled == 0 and (price is not None or status == "filled")
                    or total is not None and (filled > total or status == "filled" and filled < total))
    if conflict:
        return "uncertain", None
    if status not in TERMINAL:
        return ("working" if is_open else "uncertain"), filled if is_open else None
    if filled is None and status == "filled":
        filled = total
    if filled is None:
        refused = infer_refusal and status in ("rejected", "failed") and price is None
        return ("refused", Decimal(0)) if refused else ("uncertain", None)
    return "known", filled
