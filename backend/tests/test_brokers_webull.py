"""Webull production read-only client with a mocked transport. All identifiers are invented."""
import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
import json
import stat
import subprocess
import sys

import httpx2 as httpx
import pytest

from backend import ai_router, settings
from backend.brokers import redaction, webull_live
from backend.brokers.base import BrokerError, ConnectionState as State
from backend.brokers.identity import Identities
from backend.schwab import RateLimiter
from backend.brokers.webull_live import (ACCOUNTS, BALANCES, OPEN_ORDERS, ORDER_DETAIL, ORDER_HISTORY, POSITIONS,
                                         READ_ROUTES, WebullLiveReader)

KEY, SECRET, TOKEN = "live-app-key-1", "live-app-secret-1", "0123456789abcdef0123456789abcdef"
ACCOUNT, NUMBER = "LOJTESTACCOUNT0000000ISA", "10010048"
NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
LISTED = {"account_id": ACCOUNT, "account_number": NUMBER, "user_id": "1010046954", "account_type": "CASH",
          "account_class": "INDIVIDUAL_CASH", "account_label": "Individual Cash"}


class Broker:
    def __init__(self, mock_transport, tmp_path, routes, **options):
        self.mock = mock_transport({ACCOUNTS: [LISTED], **(routes or {})}, handler=options.pop("handler", None))
        self.identities = Identities(tmp_path / "broker-fingerprint.key")
        self.waits = []

        async def sleep(seconds):
            self.waits.append(seconds)
            self.time += seconds

        self.time = 0.0
        webull_live._limiters.clear()       # its clock is this broker's own
        self.reader = WebullLiveReader(
            self.identities, transport=self.mock.async_transport, clock=NOW.timestamp, sleep=sleep,
            new_limiter=lambda: RateLimiter(webull_live.RATE, webull_live.RATE_WINDOW, lambda: self.time))

    def run(self, read):
        async def go():
            try:
                (account, *_rest) = await self.reader.accounts()
                return await read(account.fingerprint)
            finally:
                await self.reader.aclose()
        return asyncio.run(go())

    def orders(self):
        return self.run(lambda fingerprint: self.reader.orders(fingerprint, NOW - timedelta(days=7), NOW))

    def sent(self, path):
        return [request for request in self.mock.requests if request.url.path == path]


@pytest.fixture
def token_file():
    path = settings.ENV_FILE.parent / webull_live.DEFAULT_TOKEN_PATH
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(**data):
        path.write_text(json.dumps({"token": TOKEN, "expires_at": int(NOW.timestamp() * 1000) + 60_000, **data}))
        return path

    write()
    return write


@pytest.fixture
def broker(mock_transport, tmp_path, monkeypatch, token_file):
    monkeypatch.setattr(webull_live, "_limiters", {})
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", "1")
    monkeypatch.setenv("WEBULL_LIVE_APP_KEY", KEY)
    monkeypatch.setenv("WEBULL_LIVE_APP_SECRET", SECRET)
    for name in ("WEBULL_API_KEY", "WEBULL_API_SECRET", "WEBULL_ACCESS_TOKEN", "WEBULL_PAPER_API_KEY",
                 "WEBULL_PAPER_API_SECRET", "WEBULL_PAPER_ACCESS_TOKEN"):
        monkeypatch.setenv(name, "must-not-be-used")
    return lambda routes=None, **options: Broker(mock_transport, tmp_path, routes, **options)


# --- read-only fence and credentials ------------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "/trading/orders/place", "/trading/orders/batch-place", "/trading/orders/cancel", "/trading/orders/replace",
    "/trading/orders/preview", "/auth/tokens/create", "/auth/tokens/check", "/trading/orders/get/",
    "/trading/orders/get?x=/trading/orders/place", "//trading/orders/get", "/trading/orders/get/../place",
    "/TRADING/orders/get", "/market-data/stocks/snapshots/list", ""])
def test_any_other_path_is_refused_before_a_request_is_built(broker, path, monkeypatch):
    b = broker()
    monkeypatch.setattr(webull_live, "signed_headers", lambda *a, **k: pytest.fail("a request was signed"))
    monkeypatch.setattr(httpx.Request, "__init__", lambda *a, **k: pytest.fail("a request was built"))
    with pytest.raises(BrokerError) as error:
        asyncio.run(b.reader._get(path, {}))
    assert not error.value.sent


def test_the_allow_list_is_exactly_the_six_documented_reads():
    assert set(READ_ROUTES) == {
        "/trading/accounts/list", "/trading/assets/balances/get", "/trading/assets/positions/list",
        "/trading/orders/open-orders/list", "/trading/orders/historical-orders/list", "/trading/orders/get"}


def test_requests_are_signed_gets_with_the_live_credentials_only(broker):
    b = broker({BALANCES: {"total_cash_balance": "0"}})
    b.run(b.reader.balances)
    for request in b.mock.requests:
        assert (request.method, request.url.host) == ("GET", "api.webull.com")
        assert request.headers["x-app-key"] == KEY and request.headers["x-access-token"] == TOKEN
        assert request.headers["x-signature"] and "must-not-be-used" not in str(request.headers.raw)
    assert b.sent(BALANCES)[0].url.params["account_id"] == ACCOUNT


@pytest.mark.parametrize("change", [
    {"expires_at": 1000}, {"token": ""}, {"token": None}, {"token": "bad\ntoken"}, {"status": "PENDING"},
    {"expires_at": "soon"}])
def test_a_missing_or_expired_token_is_auth_expired_and_sends_nothing(broker, token_file, change):
    token_file(**change)
    b = broker()
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.AUTH_EXPIRED and not error.value.sent and b.mock.requests == []


@pytest.mark.parametrize("value", ["", "0", "true"])
def test_reading_is_off_until_it_is_switched_on(broker, monkeypatch, value):
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", value)
    b = broker()
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.NOT_CONFIGURED and not error.value.sent and b.mock.requests == []


def test_no_token_file_and_no_keys(broker, token_file, monkeypatch):
    token_file().unlink()
    b = broker()
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.NOT_CONFIGURED and "Sign in to Webull" in str(error.value)
    monkeypatch.setenv("WEBULL_LIVE_APP_KEY", "")
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.NOT_CONFIGURED and b.mock.requests == []


def test_the_token_file_is_made_private(broker, token_file):
    path = token_file(expires_at=None)
    path.chmod(0o644)
    b = broker({BALANCES: {"total_cash_balance": "0"}})
    b.run(b.reader.balances)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("status, state", [
    (401, State.AUTH_EXPIRED), (403, State.PERMISSION_UNAVAILABLE), (429, State.RATE_LIMITED),
    (417, State.PROVIDER_ERROR), (500, State.PROVIDER_ERROR), (302, State.PROVIDER_ERROR)])
def test_http_errors_map_to_states(broker, status, state):
    b = broker({ACCOUNTS: (status, {"error_code": "X", "message": f"account {ACCOUNT}"})})
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert (error.value.state, error.value.http_status) == (state, status) and ACCOUNT not in str(error.value)
    assert len(b.mock.requests) == 1        # never retried here


@pytest.mark.parametrize("body", [{"error_code": "X", "message": "busy"}, "text", [1], [{"account_number": "1"}]])
def test_an_unexpected_answer_is_never_an_empty_account(broker, body):
    b = broker({ACCOUNTS: httpx.Response(200, json=body)})
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.PROVIDER_ERROR


def test_all_reads_with_one_key_share_one_limit(broker):
    """Never more than 2 requests per 2 seconds, over every path and every reader that uses the key."""
    b = broker({BALANCES: {"total_cash_balance": "0"}, POSITIONS: [], OPEN_ORDERS: {"data": []}, ORDER_HISTORY: {"data": []}})
    times = []
    b.mock.handler = lambda request: times.append(b.time) or b.mock._coerce(b.mock._lookup(request))

    async def everything(fingerprint):
        await b.reader.balances(fingerprint)
        await b.reader.positions(fingerprint)
        await b.reader.orders(fingerprint, NOW - timedelta(days=7), NOW)

    b.run(everything)
    b.reader = WebullLiveReader(b.identities, transport=b.mock.async_transport, clock=NOW.timestamp, sleep=b.reader.sleep)
    b.run(everything)
    assert len(times) == 10 and all(later - first > 2 for first, later in zip(times, times[2:]))


def test_waiting_for_the_limit_is_bounded(broker, monkeypatch):
    b = broker()
    monkeypatch.setitem(webull_live._limiters, KEY, RateLimiter(1, 60, lambda: 0.0))
    webull_live._limiters[KEY].reserve()
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.RATE_LIMITED and not error.value.sent and b.mock.requests == []


def test_only_a_discovered_account_can_be_read(broker):
    """The reader never lists accounts by itself: that could bring a disconnected provider back."""
    b = broker()
    for read in (b.reader.balances, b.reader.positions, lambda f: b.reader.orders(f, NOW - timedelta(days=1), NOW)):
        with pytest.raises(BrokerError) as error:
            asyncio.run(read("0" * 64))
        assert not error.value.sent
    assert b.mock.requests == []


@pytest.mark.parametrize("token", ["abc123-def456", "eyJhbGciOiJIUzI1NiJ9.payload.sig", "abc_def_123", "a+b/c~d1234==",
                                   f"  {TOKEN}\n"])
def test_every_usual_token_alphabet_is_accepted(broker, token_file, token):
    token_file(token=token)
    b = broker({BALANCES: {"total_cash_balance": "0"}})
    b.run(b.reader.balances)
    assert b.sent(BALANCES)[0].headers["x-access-token"] == token.strip()
    assert token.strip() not in ai_router.outbound({"note": f"sent {token} today"})["note"]


@pytest.mark.parametrize("token", ["abc 123 def", "abc123\r\nx-evil: 1", "short", "é" * 20, "a" * 2049, "abc123;def456", 12345678])
def test_an_unsafe_token_is_refused(broker, token_file, token):
    token_file(token=token)
    b = broker()
    with pytest.raises(BrokerError) as error:
        b.orders()
    assert error.value.state is State.AUTH_EXPIRED and b.mock.requests == []


# --- parsing ------------------------------------------------------------------------------------------------------

def test_account_types(broker):
    b = broker({ACCOUNTS: [LISTED, {"account_id": "B" * 20, "account_type": "MARGIN", "account_class": "INDIVIDUAL_MARGIN"},
                           {"account_id": "C" * 20, "account_type": "CASH", "account_class": "ROTH_IRA"},
                           {"account_id": "D" * 20}]})
    found = asyncio.run(b.reader.accounts())
    assert [row.account_type for row in found] == ["cash", "margin", "ira", "unknown"] and found[0].mask == "••0048"
    assert ACCOUNT not in repr(found) and NUMBER not in repr(found)


def test_balances(broker):
    body = {"total_asset_currency": "USD", "total_cash_balance": "485705.05", "total_net_liquidation_value": "727687.04",
            "day_trades_left": "UNLIMITED", "account_currency_assets": [
                {"currency": "HKD", "buying_power": "1"},
                {"currency": "USD", "buying_power": "2.32435219E8", "option_buying_power": "0.0", "settled_cash": "400000",
                 "unsettled_cash": "", "day_buying_power": None}]}
    b = broker({BALANCES: body})
    found = b.run(b.reader.balances)
    assert (found.equity, found.cash, found.buying_power) == (D("727687.04"), D("485705.05"), D("232435219"))
    assert (found.option_buying_power, found.settled_cash) == (D(0), D(400000))
    assert found.unsettled_cash is None and found.day_trading_buying_power is None


def test_omitted_balances_stay_unknown(broker):
    b = broker({BALANCES: {"account_currency_assets": [{"currency": "USD", "option_buying_power": "0"}]}})
    started, found = datetime.now(UTC), b.run(b.reader.balances)
    assert {getattr(found, name) for name in ("equity", "cash", "buying_power", "settled_cash", "unsettled_cash")} == {None}
    assert found.option_buying_power == 0 and found.as_of >= started


@pytest.mark.parametrize("body", [{}, {"account_currency_assets": []}, {"somethingNew": "5"}, {"total_cash_balance": "n/a"},
                                  {"account_currency_assets": [{"currency": "HKD", "cash_balance": "5"}]}])
def test_a_response_without_any_balance_is_an_error(broker, body):
    b = broker({BALANCES: httpx.Response(200, json=body)})
    with pytest.raises(BrokerError) as error:
        b.run(b.reader.balances)
    assert error.value.state is State.PROVIDER_ERROR and "stated no balance" in str(error.value)


def test_a_balance_is_as_old_as_the_start_of_its_read(broker):
    b = broker({BALANCES: {"total_cash_balance": "0"}})
    sent = []
    b.mock.handler = lambda request: sent.append(datetime.now(UTC)) or b.mock._coerce(b.mock._lookup(request))
    assert b.run(b.reader.balances).as_of <= sent[-1]


OPTION_LEG = {"leg_id": "L1", "symbol": "SPY", "quantity": "2", "option_type": "CALL", "option_expire_date": "2026-12-18",
              "option_exercise_price": "600.5", "option_contract_multiplier": "100"}


def test_positions(broker):
    b = broker({POSITIONS: [
        {"position_id": "P1", "currency": "USD", "quantity": "3.5", "symbol": "AAPL", "option_strategy": "SINGLE",
         "instrument_type": "EQUITY", "last_price": "190.10", "cost_price": "187.123", "unrealized_profit_loss": "10.42"},
        {"quantity": "2", "symbol": "SPY", "option_strategy": "SINGLE", "instrument_type": "OPTION", "last_price": "3.10",
         "cost_price": "2.00", "unrealized_profit_loss": "220", "legs": [OPTION_LEG]},
        {"quantity": "-4", "symbol": "TSLA", "instrument_type": "EQUITY", "last_price": "400"},
        {"quantity": "1", "symbol": "SPY", "option_strategy": "VERTICAL", "instrument_type": "OPTION", "last_price": "1",
         "legs": [OPTION_LEG, {**OPTION_LEG, "option_exercise_price": "610"}]},
        {"quantity": "1", "symbol": "ESZ6", "instrument_type": "FUTURES", "last_price": "6000"},
        {"symbol": "NVDA", "instrument_type": "EQUITY", "cost": "9", "market_value": "12.5"}]})
    page = b.run(b.reader.positions)
    stock, option, short, spread, future, bare = page.rows
    assert page.complete and (stock.long_quantity, stock.average_price, stock.open_pnl) == (D("3.5"), D("187.123"), D("10.42"))
    assert stock.market_value == D("665.35") and stock.market_value_estimated and stock.day_pnl is None
    assert (option.symbol, option.underlying, option.strike) == ("SPY261218C00600500", "SPY", D("600.5"))
    assert (option.expiry, option.option_type, option.market_value) == (date(2026, 12, 18), "CALL", D("620.00"))
    assert (short.long_quantity, short.short_quantity, short.market_value) == (0, 4, -1600)
    assert spread.symbol == "SPY" and spread.strike is None and [leg.strike for leg in spread.legs] == [D("600.5"), 610]
    assert spread.market_value is None and future.market_value is None
    assert (bare.long_quantity, bare.average_price) == (None, None)
    assert bare.market_value == D("12.5") and not bare.market_value_estimated


def test_an_empty_position_list_is_a_complete_answer_and_a_long_one_is_not(broker):
    b = broker({POSITIONS: []})
    page = b.run(b.reader.positions)
    assert page.rows == () and page.complete
    b = broker({POSITIONS: [{"symbol": "A", "quantity": "1"}] * 100})
    assert not b.run(b.reader.positions).complete


# --- orders -------------------------------------------------------------------------------------------------------

def order(order_id, status="SUBMITTED", **extra):
    client = f"CLIENT{order_id}"
    return {"combo_type": "NORMAL", "client_order_id": client, "orders": [{
        "order_id": order_id, "client_order_id": client, "symbol": "AAPL", "instrument_type": "EQUITY", "side": "BUY",
        "status": status, "order_type": "LIMIT", "limit_price": "187.5", "total_quantity": "100",
        "place_time_at": "2026-12-22T14:30:00.385Z", **extra}]}


def test_pagination_follows_the_key_to_the_last_page(broker):
    def pages(prefix, count):
        def reply(request):
            page = int(request.url.params.get("pagination_key", "0"))
            body = {"data": [order(f"{prefix}{page}", "FILLED", filled_quantity="100")]}
            return httpx.Response(200, json=body | ({"pagination_key": str(page + 1)} if page + 1 < count else {}))
        return reply

    b = broker({OPEN_ORDERS: pages("OPEN", 3), ORDER_HISTORY: pages("HIST", 2)})
    page = b.orders()
    assert {row.broker_order_id for row in page.rows} == {"OPEN0", "OPEN1", "OPEN2", "HIST0", "HIST1"} and page.complete
    assert [r.url.params.get("pagination_key") for r in b.sent(OPEN_ORDERS)] == [None, "1", "2"]
    assert all(r.url.params["account_id"] == ACCOUNT for r in b.sent(OPEN_ORDERS))
    params = b.sent(ORDER_HISTORY)[1].url.params
    assert (params["start_time"], params["end_time"]) == ("2026-12-16T15:00:00.000Z", "2026-12-24T15:00:00.000Z")     # see ``newest``


def test_a_repeated_key_or_too_many_pages_ends_as_incomplete(broker):
    b = broker({OPEN_ORDERS: {"data": [], "pagination_key": "same"}, ORDER_HISTORY: {"data": []}})
    assert not b.orders().complete and len(b.sent(OPEN_ORDERS)) == 2
    endless = lambda r: httpx.Response(200, json={  # noqa: E731
        "data": [], "pagination_key": r.url.params.get("pagination_key", "") + "x"})
    b = broker({OPEN_ORDERS: {"data": []}, ORDER_HISTORY: endless})
    assert not b.orders().complete and len(b.sent(ORDER_HISTORY)) == webull_live.HISTORY_PAGES


@pytest.mark.parametrize("extra, outcome, filled, remaining", [
    (dict(status="SUBMITTED", filled_quantity="0"), "working", 0, 100),
    (dict(status="PARTIAL_FILLED", filled_quantity="40", filled_price="187"), "working", 40, 60),
    (dict(status="PENDING"), "working", None, None),
    (dict(status="FILLED", filled_quantity="100", filled_price="187.4"), "known", 100, None),
    (dict(status="CANCELLED", filled_quantity="40"), "known", 40, None),
    (dict(status="CANCELLED"), "uncertain", None, None),
    (dict(status="FAILED", filled_price="0"), "refused", 0, None),
    (dict(status="FAILED", filled_price="187"), "uncertain", None, None),
    (dict(status="FAILED", filled_quantity="0", filled_price="187"), "uncertain", None, None),
    (dict(status="CANCELLED", filled_quantity="150"), "uncertain", None, None),
    (dict(status="PARTIAL_FILLED", filled_quantity="150"), "uncertain", None, None),
    (dict(status="FILLED", filled_quantity="60"), "uncertain", None, None),
    (dict(status="FILLED", filled_quantity="n/a"), "uncertain", None, None),
    (dict(status="SOMETHING_NEW", filled_quantity="40"), "uncertain", None, None),
    (dict(status="SOMETHING_NEW"), "uncertain", None, None)])
def test_order_outcomes(broker, extra, outcome, filled, remaining):
    b = broker({OPEN_ORDERS: {"data": [order("ORDER1", **extra)]}, ORDER_HISTORY: {"data": []}})
    (found,) = b.orders().rows
    assert (found.outcome, found.filled, found.remaining) == (outcome, filled, remaining)
    assert found.partial is (None if filled is None else 0 < filled < 100)
    assert found.entered_at == datetime(2026, 12, 22, 14, 30, 0, 385000, tzinfo=UTC) and "ORDER1" not in repr(found)


def test_lagging_lists_are_settled_by_the_order_itself(broker):
    """Open and history disagree: a finished order wins, and one missing from the open list is read on its own."""
    def detail(request):
        client = request.url.params["client_order_id"]
        return httpx.Response(200, json=order("GONE", "FILLED", filled_quantity="100")) if client == "CLIENTGONE" \
            else httpx.Response(417, json={"error_code": "OPENAPI_PARAM_ERR"})

    b = broker({OPEN_ORDERS: {"data": [order("BOTH"), order("REST")]},
                ORDER_HISTORY: {"data": [order("BOTH", "FILLED", filled_quantity="100"), order("GONE"), order("LOST")]},
                ORDER_DETAIL: detail})
    found = {row.broker_order_id: row.outcome for row in b.orders().rows}
    assert found == {"BOTH": "known", "REST": "working", "GONE": "known", "LOST": "uncertain"}
    assert [r.url.params["client_order_id"] for r in b.sent(ORDER_DETAIL)] == ["CLIENTGONE", "CLIENTLOST"]


def test_order_detail_reads_are_bounded(broker):
    b = broker({OPEN_ORDERS: {"data": []}, ORDER_HISTORY: {"data": [order(f"LAG{i}") for i in range(9)]},
                ORDER_DETAIL: (417, {})})
    assert {row.outcome for row in b.orders().rows} == {"uncertain"}
    assert len(b.sent(ORDER_DETAIL)) == webull_live.DETAIL_READS


def test_option_and_bracket_orders(broker):
    leg = {"symbol": "SPY", "side": "BUY", "quantity": "1", "option_type": "PUT", "strike_price": "600",
           "option_expire_date": "2026-12-18", "option_contract_multiplier": "100"}
    group = order("MAIN", symbol="SPY", instrument_type="OPTION", legs=[leg], position_intent="BUY_TO_OPEN")
    group["orders"].append({**order("STOP", stop_price="1.5")["orders"][0], "side": "SELL"})
    b = broker({OPEN_ORDERS: {"data": [group]}, ORDER_HISTORY: {"data": []}})
    main, stop = b.orders().rows
    assert (main.symbol, main.side, main.legs) == ("SPY261218P00600000", "BUY_TO_OPEN", ())
    assert (stop.side, stop.stop_price) == ("SELL", D("1.5"))


def only(b):
    (found,) = b.orders().rows
    return found


def lists(opened, history, detail=(417, {})):
    return {OPEN_ORDERS: {"data": opened}, ORDER_HISTORY: {"data": history}, ORDER_DETAIL: detail}


PARTIAL = order("ORDER1", "PARTIAL_FILLED", filled_quantity="40")


@pytest.mark.parametrize("status, filled", [("CANCELLED", "0"), ("CANCELLED", "39"), ("CANCELLED", None), ("REJECTED", None)])
def test_history_cannot_take_back_fills_the_open_list_proved(broker, status, filled):
    found = only(broker(lists([PARTIAL], [order("ORDER1", status, filled_quantity=filled)])))
    assert (found.outcome, found.filled, found.partial, found.remaining) == ("uncertain", None, None, None)


@pytest.mark.parametrize("detail, outcome, filled", [
    (order("ORDER1", "CANCELLED", filled_quantity="40"), "known", 40),
    (order("ORDER1", "CANCELLED", filled_quantity="0"), "uncertain", None),
    (order("ORDER1", "PARTIAL_FILLED", filled_quantity="10"), "uncertain", None),
    (order("OTHER", "CANCELLED", filled_quantity="40"), "uncertain", None)])
def test_a_contradiction_is_settled_only_by_a_detail_that_covers_the_proven_fills(broker, detail, outcome, filled):
    b = broker(lists([PARTIAL], [order("ORDER1", "CANCELLED", filled_quantity="0")], detail))
    found = only(b)
    assert (found.outcome, found.filled) == (outcome, filled) and len(b.sent(ORDER_DETAIL)) == 1


def test_later_fills_in_history_are_progress_not_a_contradiction(broker):
    b = broker(lists([PARTIAL], [order("ORDER1", "CANCELLED", filled_quantity="60")]))
    assert (only(b).outcome, only(b).filled) == ("known", 60) and b.sent(ORDER_DETAIL) == []
    assert only(broker(lists([PARTIAL], [order("ORDER1", "PARTIAL_FILLED", filled_quantity="60")]))).filled == 60
    assert only(broker(lists([PARTIAL], [order("ORDER1", "FILLED")]))).filled == 100


def test_two_different_endings_of_one_order_are_a_contradiction(broker):
    found = only(broker(lists([], [order("ORDER1", "CANCELLED", filled_quantity="0"),
                                   order("ORDER1", "FILLED", filled_quantity="100")])))
    assert (found.outcome, found.filled) == ("uncertain", None)


def test_an_unproven_order_keeps_no_stale_fill(broker):
    found = only(broker(lists([], [order("ORDER1", filled_quantity="0")])))
    assert (found.outcome, found.filled, found.partial) == ("uncertain", None, None)


@pytest.mark.parametrize("swap", [False, True])
def test_an_order_without_an_id_yet_is_not_listed_twice(broker, swap):
    early = order("ORDER1", "PENDING")
    del early["orders"][0]["order_id"]
    rows = [early], [order("ORDER1", "SUBMITTED")]
    found = only(broker(lists(*(reversed(rows) if swap else rows), detail=order("ORDER1", "SUBMITTED"))))
    assert (found.broker_order_id, found.outcome) == ("ORDER1", "working")


def test_orders_that_share_a_client_id_stay_separate(broker):
    group = order("ORDER1")
    group["orders"].append({**group["orders"][0], "order_id": "ORDER2"})
    assert [row.broker_order_id for row in broker(lists([group], [])).orders().rows] == ["ORDER1", "ORDER2"]


def test_orders_of_one_group_without_ids_stay_separate(broker):
    group = order("ORDER1")
    for name in ("order_id", "client_order_id"):
        del group["orders"][0][name]
    group["orders"].append({**group["orders"][0], "side": "SELL"})
    assert [row.side for row in broker(lists([group], [])).orders().rows] == ["BUY", "SELL"]


def test_client_ids_are_registered_before_an_order_is_read_on_its_own(broker):
    seen = []

    def detail(request):
        seen.append(redaction.redact_ids("CLIENTORDER1 COMBOCLIENT1 ORDER1-X"))
        return httpx.Response(417, json={})

    broker(lists([], [order("ORDER1", client_combo_order_id="COMBOCLIENT1")], detail)).orders()
    assert seen == ["[redacted] [redacted] [redacted]"]


@pytest.mark.parametrize("opened, history, wrong", [
    (dict(status="SUBMITTED", filled_price="187.50"), dict(status="CANCELLED", filled_quantity="0"), "known"),
    (dict(status="PARTIAL_FILLED", filled_quantity="n/a"), dict(status="CANCELLED", filled_quantity="0"), "known"),
    (dict(status="PARTIAL_FILLED", filled_quantity="-5"), dict(status="CANCELLED", filled_quantity="0"), "known"),
    (dict(status="REJECTED", filled_price="187.50"), dict(status="REJECTED"), "refused"),
    (dict(status="SUBMITTED", filled_quantity="0"), dict(status="SUBMITTED", filled_price="187.50"), "working")])
@pytest.mark.parametrize("swap", [False, True])
def test_evidence_on_the_other_list_is_never_ignored(broker, opened, history, wrong, swap):
    pair = [order("ORDER1", **opened)], [order("ORDER1", **history)]
    b = broker(lists(*(reversed(pair) if swap else pair)))
    found = only(b)
    assert (found.outcome, found.filled, found.partial) == ("uncertain", None, None), f"was {wrong}"
    assert len(b.sent(ORDER_DETAIL)) == 1


@pytest.mark.parametrize("detail, outcome, filled", [
    (order("ORDER1", "CANCELLED", filled_quantity="0"), "uncertain", None),
    (order("ORDER1", "CANCELLED", filled_quantity="40", filled_price="187.50"), "known", 40)])
def test_a_reported_price_is_settled_only_by_a_detail_with_a_fill(broker, detail, outcome, filled):
    found = only(broker(lists([order("ORDER1", filled_price="187.50")],
                              [order("ORDER1", "CANCELLED", filled_quantity="0")], detail)))
    assert (found.outcome, found.filled) == (outcome, filled)


def test_fractional_fills_depend_on_the_instrument(broker):
    leg = {"symbol": "SPY", "side": "BUY", "quantity": "1", "option_type": "PUT", "strike_price": "600",
           "option_expire_date": "2026-12-18"}
    part = dict(status="CANCELLED", total_quantity="1", filled_quantity="0.25")
    rows = broker(lists([order("SHARES", **part), order("COIN", instrument_type="CRYPTO", symbol="BTCUSD", **part),
                         order("OPTION", instrument_type="OPTION", legs=[leg], **part),
                         order("SPREAD", legs=[leg, leg], **part)], [])).orders().rows
    assert [(row.outcome, row.filled) for row in rows] == [("known", D("0.25"))] * 2 + [("uncertain", None)] * 2


def test_the_login_stamp_changes_only_with_the_login(broker, token_file, monkeypatch):
    b = broker()
    first = b.reader.login_stamp()
    path = token_file()                         # written again with the same token
    assert first is not None and b.reader.login_stamp() == first and TOKEN not in str(first)
    token_file(token="another-token-123")
    second = b.reader.login_stamp()
    assert second not in (None, first)
    monkeypatch.setenv("WEBULL_LIVE_APP_SECRET", "another-secret")
    assert b.reader.login_stamp() not in (None, second)
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", "0")
    assert b.reader.login_stamp() is None
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", "1")
    path.unlink()
    assert b.reader.login_stamp() is None and b.mock.requests == []


def test_the_login_stamp_is_the_same_in_another_process(broker):
    """It is compared with a saved one. Python's own ``hash`` differs in every process."""
    code = "import hashlib, json, sys; print(hashlib.sha256(json.dumps(sys.argv[1:]).encode()).hexdigest())"
    key, secret = (webull_live.settings.setting(f"WEBULL_LIVE_APP_{name}") for name in ("KEY", "SECRET"))
    other = subprocess.run([sys.executable, "-c", code, key, secret, TOKEN], capture_output=True, text=True, check=True)
    assert broker().reader.login_stamp() == other.stdout.strip()


def test_unusual_order_ids_never_push_the_token_out_of_redaction(broker):
    b = broker({BALANCES: {"total_cash_balance": "0"}})
    b.run(b.reader.balances)
    for index in range(500):
        b.identities.order_ref("webull", f"client.order:{index:04d}")
    for clean in (redaction.redact, ai_router.redact_personal):
        assert clean(f"sent {TOKEN} for {ACCOUNT}") == "sent [redacted] for [redacted]"


# --- what live orders will need (Prompt 87): Webull is not traded yet ---------------------------------------------

@pytest.mark.parametrize("date, ahead, end", [
    ("Wed, 23 Dec 2026 15:00:00 GMT", 0, "2026-12-23"), ("Wed, 23 Dec 2026 14:59:30 GMT", 29, "2026-12-23"),
    ("Wed, 23 Dec 2026 15:00:30 GMT", -30, "2026-12-24"), (None, None, "2026-12-24")])
def test_a_list_says_how_far_our_clock_is_ahead_and_does_not_end_too_early(broker, date, ahead, end):
    answer = lambda body: httpx.Response(200, json=body, headers={} if date is None else {"Date": date})
    b = broker({ACCOUNTS: answer([LISTED]), OPEN_ORDERS: answer({"data": []}), ORDER_HISTORY: answer({"data": []})})
    found = b.orders().ahead
    assert found is None if ahead is None else abs(found - timedelta(seconds=ahead)) < timedelta(seconds=0.5)
    assert b.sent(ORDER_HISTORY)[0].url.params["end_time"] == f"{end}T15:00:00.000Z"


def test_an_order_says_what_the_gateway_has_to_know(broker):
    leg = {"symbol": "SPY", "side": "SELL", "quantity": "1", "option_type": "CALL", "strike_price": "600",
           "option_expire_date": "2027-01-15", "option_contract_multiplier": "100"}
    over = dict(filled_quantity="100", filled_price="600", filled_time_at="2026-12-22T14:31:00.000Z")
    b = broker(lists([order("RESTS", time_in_force="GTC", instrument_type="STOCK"), order("OPTION", instrument_type="OPTION", legs=[leg])],
                     [order("DONE", "FILLED", **over)]))
    stock, option, done = sorted(b.orders().rows, key=lambda row: ["RESTS", "OPTION", "DONE"].index(row.broker_order_id))
    assert (stock.asset_type, stock.duration, stock.client_id, stock.closed_at) == ("equity", "GTC", "CLIENTRESTS", None)
    assert (option.asset_type, option.symbol, option.underlying, option.multiplier) == ("option", "SPY270115C00600000", "SPY", D(100))
    assert done.closed_at == datetime(2026, 12, 22, 14, 31, tzinfo=UTC) and "CLIENT" not in repr((stock, option, done))


@pytest.mark.parametrize("extra, wanted", [
    (dict(total_day_profit_loss="-120.50", open_margin_calls="0"), (D("10120.50"), False)),
    (dict(total_day_profit_loss="20", open_margin_calls="350.00"), (D("9980"), True)), ({}, (None, None)),
    (dict(total_day_profit_loss="n/a", open_margin_calls="none"), (None, None))])
def test_the_start_of_the_day_and_margin_calls(broker, extra, wanted):
    """What the daily loss limit and the restrictions are checked against. Anything not stated stays unknown, which blocks buying."""
    b = broker({BALANCES: {"total_asset_currency": "USD", "total_net_liquidation_value": "10000", **extra}})
    found = b.run(b.reader.balances)
    assert (found.start_equity, found.in_call) == wanted and found.closing_only is None


def one(b, client="CLIENTGONE"):
    return b.run(lambda fingerprint: b.reader.order(fingerprint, client))


def test_one_order_is_read_by_the_id_it_was_placed_with(broker):
    b = broker({ORDER_DETAIL: order("GONE", "FILLED", filled_quantity="100", filled_price="600")})
    found = one(b)
    assert (found.outcome, found.filled, found.client_id, found.broker_order_id) == ("known", 100, "CLIENTGONE", "GONE")
    (request,) = b.sent(ORDER_DETAIL)
    assert dict(request.url.params) == {"account_id": ACCOUNT, "client_order_id": "CLIENTGONE"}


def test_only_webulls_own_words_say_that_there_is_no_such_order(broker):
    """Anything else leaves the outcome of a lost answer open."""
    missing = (417, {"error_code": "OPENAPI_PARAM_ERR", "message": "Order not present."})
    assert one(broker({ORDER_DETAIL: missing})) is None
    other = lambda code, message: (417, {"error_code": code, "message": message})
    nameless = order("GONE")
    del nameless["orders"][0]["order_id"]       # its reference would not be the one the order has in the lists
    for answer in (other("OPENAPI_PARAM_ERR", "Account not present."), other("OPENAPI_PARAM_ERR", "Bad account."),
                   other("SOMETHING_NEW", "Order not present."), (417, "Order not present."), (417, [1]), (500, missing[1]), (404, {}),
                   {}, {"orders": []}, order("OTHER"), nameless, httpx.ReadTimeout("x")):
        with pytest.raises(BrokerError):
            one(broker({ORDER_DETAIL: answer}))
