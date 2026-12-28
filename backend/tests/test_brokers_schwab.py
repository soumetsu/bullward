"""Schwab read-only accounts through the real SchwabClient and a mocked transport. All identifiers are invented."""
import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
import itertools
from types import SimpleNamespace
from unittest import mock

import httpx2 as httpx
import pytest

from backend import ai_router, schwab, venues
from backend.brokers.base import BrokerError, ConnectionState as State, classify
from backend.brokers.identity import Identities
from backend.brokers import schwab_accounts
from backend.brokers.schwab_accounts import OPEN, SchwabAccounts

MARGIN, CASH = "87654321", "11223344"
HASHES = {MARGIN: "A1B2C3D4E5F60718293A4B5C6D7E8F90", CASH: "0F1E2D3C4B5A69788796A5B4C3D2E1F0"}
NUMBERS = "/trader/v1/accounts/accountNumbers"
ACCOUNTS = "/trader/v1/accounts"
NOW = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)

STOCK = {"longQuantity": 10.0, "shortQuantity": 0.0, "averagePrice": 187.123456, "marketValue": 1912.5,
         "currentDayProfitLoss": -3.25, "longOpenProfitLoss": 41.27, "shortOpenProfitLoss": 0.0,
         "instrument": {"assetType": "EQUITY", "symbol": "AAPL", "cusip": "037833100"}}
SHORT_PUT = {"longQuantity": 0.0, "shortQuantity": 2.0, "averagePrice": 1.5, "marketValue": -250.0,
             "shortOpenProfitLoss": 50.0,
             "instrument": {"assetType": "OPTION", "symbol": "SPY   261218P00600500", "putCall": "PUT",
                            "underlyingSymbol": "SPY", "optionMultiplier": 100}}


def account(number, balances=None, kind="MARGIN", **extra):
    return {"securitiesAccount": {"type": kind, "accountNumber": number, "currentBalances": balances or {}, **extra}}


ROWS = [account(MARGIN, {"liquidationValue": 10250.75, "equity": 9000, "cashBalance": 0.1, "buyingPower": 20000.5,
                         "dayTradingBuyingPower": 41000, "optionBuyingPower": 10000}, positions=[STOCK, SHORT_PUT]),
        account(CASH, {"totalCash": 0, "cashAvailableForTrading": 0, "liquidationValue": 0}, "CASH", positions=[])]


class Broker:
    def __init__(self, mock_transport, tmp_path, routes=None, **handler):
        self.mock = mock_transport({
            NUMBERS: [{"accountNumber": number, "hashValue": value} for number, value in HASHES.items()],
            **{f"{ACCOUNTS}/{HASHES[row['securitiesAccount']['accountNumber']]}": row for row in ROWS}, **(routes or {})},
            **handler)
        now = datetime.now(UTC).timestamp()
        self.client = schwab.SchwabClient(transport=self.mock.async_transport, path=tmp_path / "schwab-token.json")
        self.client._save({"access_token": "ACCESS-1", "refresh_token": "REFRESH-1", "access_expires_at": now + 1700,
                           "refresh_issued_at": now, "refresh_expires_at": now + 6 * 86400})
        self.identities = Identities(tmp_path / "broker-fingerprint.key")
        self.adapter = SchwabAccounts(self.identities, self.client)

    def run(self, coroutine):
        async def go():
            try:
                return await coroutine
            finally:
                await self.client.aclose()
        return asyncio.run(go())

    def paths(self):
        return [request.url.path for request in self.mock.requests]


@pytest.fixture
def broker(mock_transport, tmp_path, monkeypatch):
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "client-secret-value")
    return lambda routes=None, **handler: Broker(mock_transport, tmp_path, routes, **handler)


def test_discovery_maps_numbers_to_hashes_and_shows_only_masks(broker):
    b = broker()
    margin, cash = b.run(b.adapter.accounts())
    assert (margin.mask, margin.account_type, cash.mask, cash.account_type) == ("••4321", "unknown", "••3344", "unknown")
    assert margin.options_level is None and b.identities.resolve("schwab", margin.fingerprint)["hash"] == HASHES[MARGIN]
    assert b.paths() == [NUMBERS]       # no balances or positions of accounts that may not be linked
    assert MARGIN not in repr((margin, cash)) and HASHES[MARGIN] not in repr((margin, cash))


def test_balances_and_positions_come_from_one_response(broker):
    b = broker()

    async def read():
        margin, _ = await b.adapter.accounts()
        return await b.adapter.balances(margin.fingerprint), await b.adapter.positions(margin.fingerprint)

    balances, positions = b.run(read())
    assert len(b.mock.requests) == 2
    assert (balances.equity, balances.cash, balances.buying_power) == (D("10250.75"), D("0.1"), D("20000.5"))
    assert (balances.option_buying_power, balances.day_trading_buying_power) == (D(10000), D(41000))
    assert balances.settled_cash is None and balances.unsettled_cash is None
    stock, option = positions.rows
    assert (stock.symbol, stock.long_quantity, stock.average_price) == ("AAPL", D(10), D("187.123456"))
    assert (stock.market_value, stock.day_pnl, stock.open_pnl) == (D("1912.5"), D("-3.25"), D("41.27"))
    assert (option.symbol, option.underlying, option.option_type) == ("SPY261218P00600500", "SPY", "PUT")
    assert (option.expiry, option.strike, option.multiplier) == (date(2026, 12, 18), D("600.5"), D(100))
    assert (option.short_quantity, option.open_pnl, option.day_pnl) == (D(2), D(50), None)
    assert not option.market_value_estimated


def test_each_refresh_reads_the_account_again(broker):
    b = broker()

    async def read():
        for _ in range(2):
            margin, _ = await b.adapter.accounts()
            await b.adapter.balances(margin.fingerprint)
            await b.adapter.positions(margin.fingerprint)

    b.run(read())
    assert b.paths() == [NUMBERS, f"{ACCOUNTS}/{HASHES[MARGIN]}"] * 2


def test_later_reads_use_the_hash_never_the_number(broker, monkeypatch):
    path = f"{ACCOUNTS}/{HASHES[MARGIN]}"
    b = broker({path: ROWS[0], path + "/orders": []})
    monkeypatch.setattr("backend.brokers.schwab_accounts.REUSE_SECONDS", 0)

    async def read():
        margin, _ = await b.adapter.accounts()
        await b.adapter.balances(margin.fingerprint)
        await b.adapter.orders(margin.fingerprint, NOW - timedelta(days=1), NOW)

    b.run(read())
    assert b.paths() == [NUMBERS, path, path + "/orders", path + "/orders"]       # these answers have no Date, see ``newest``
    assert all(MARGIN not in str(request.url) and request.method == "GET" for request in b.mock.requests)


def test_omitted_fields_stay_unknown(broker):
    b = broker({f"{ACCOUNTS}/{HASHES[MARGIN]}": {"securitiesAccount": {
                    "accountNumber": MARGIN, "currentBalances": {"dayTradingBuyingPower": 1}}},
                NUMBERS: [{"accountNumber": MARGIN, "hashValue": HASHES[MARGIN]}]})

    async def read():
        (found,) = await b.adapter.accounts()
        return found, await b.adapter.balances(found.fingerprint), await b.adapter.positions(found.fingerprint)

    found, balances, positions = b.run(read())
    assert found.account_type == "unknown" and positions is None
    assert [getattr(balances, name) for name in ("equity", "cash", "buying_power", "unsettled_cash")] == [None] * 4


EMPTY = dict.fromkeys(("longMarketValue", "shortMarketValue", "longOptionMarketValue", "shortOptionMarketValue",
                       "mutualFundValue", "bondValue", "moneyMarketFund"), 0.0)
CASH_ONLY = {**EMPTY, "liquidationValue": 1000, "cashBalance": 1000, "totalCash": 1000, "unsettledCash": 0,
             "cashAvailableForTrading": 1000, "cashAvailableForWithdrawal": 1000}


def read_account(broker, changed, **body):
    """(balances, positions) of an account with these balances. A None takes a field away."""
    now = {key: value for key, value in {**CASH_ONLY, **changed}.items() if value is not None}
    b = broker({f"{ACCOUNTS}/{HASHES[MARGIN]}": {"securitiesAccount": {"type": "CASH", "currentBalances": now, **body}},
                NUMBERS: [{"accountNumber": MARGIN, "hashValue": HASHES[MARGIN]}]})

    async def read():
        (found,) = await b.adapter.accounts()
        return await b.adapter.balances(found.fingerprint), await b.adapter.positions(found.fingerprint)
    return b.run(read())


@pytest.mark.parametrize("value", [5, "unreadable"])
def test_a_holding_that_schwab_values_under_another_name_is_not_an_empty_account(broker, value):
    """The real answer also has ``longNonMarginableMarketValue`` (Gate D-RO)."""
    assert read_account(broker, {"longNonMarginableMarketValue": 0})[1].rows == ()
    for name in ("longNonMarginableMarketValue", "longStockValue"):
        assert read_account(broker, {name: value})[1] is None


def test_schwab_leaves_out_the_list_of_an_account_without_positions(broker):
    """As measured on Dec 23, 2026. Only when every value of a holding is stated as zero does that mean "none"."""
    assert read_account(broker, {})[1].rows == ()
    for name in EMPTY:
        assert read_account(broker, {name: 0.01})[1] is None and read_account(broker, {name: None})[1] is None, name


@pytest.mark.parametrize("changed, settled", [
    ({}, D(1000)), ({"unsettledCash": 400}, D(600)), ({"cashAvailableForTrading": 700}, D(700)),
    ({"cashAvailableForWithdrawal": 250.5}, D("250.5")), ({"cashAvailableForWithdrawal": -5}, D(0)),
    ({"unsettledCash": -300}, D(1000)), ({"cashBalance": 900}, D(900)), ({"unsettledCash": None}, None), ({"totalCash": None}, None),
    ({"cashAvailableForTrading": None}, None), ({"cashAvailableForWithdrawal": None}, None)])
def test_settled_cash_is_the_least_that_schwab_states(broker, changed, settled):
    assert read_account(broker, changed)[0].settled_cash == settled


@pytest.mark.parametrize("status, state", [(403, State.PERMISSION_UNAVAILABLE), (429, State.RATE_LIMITED),
                                           (500, State.PROVIDER_ERROR), (503, State.PROVIDER_ERROR),
                                           (404, State.PROVIDER_ERROR)])
def test_http_errors_map_to_states(broker, status, state):
    b = broker({NUMBERS: (status, {"message": f"account {MARGIN} secret detail"})})
    with pytest.raises(BrokerError) as error:
        b.run(b.adapter.accounts())
    assert error.value.state is state and MARGIN not in str(error.value) and "detail" not in str(error.value)
    assert len(b.mock.requests) == 1


def test_a_network_failure_is_a_provider_error(broker):
    b = broker({NUMBERS: httpx.ConnectTimeout("no route")})
    with pytest.raises(BrokerError) as error:
        b.run(b.adapter.accounts())
    assert error.value.state is State.PROVIDER_ERROR


def test_401_refreshes_the_token_once_and_then_reports_an_expired_login(broker):
    token = {"access_token": "ACCESS-2", "refresh_token": "REFRESH-1", "expires_in": 1800}
    b = broker({NUMBERS: (401, {}), "/v1/oauth/token": token})
    with pytest.raises(BrokerError) as error:
        b.run(b.adapter.accounts())
    assert error.value.state is State.AUTH_EXPIRED and error.value.sent
    assert b.paths() == [NUMBERS, "/v1/oauth/token", NUMBERS]
    # a token that had merely gone stale recovers without bothering the owner
    replies = iter([(401, {}), [{"accountNumber": MARGIN, "hashValue": HASHES[MARGIN]}]])
    b = broker({NUMBERS: lambda request: b.mock._coerce(next(replies)), "/v1/oauth/token": token})
    assert len(b.run(b.adapter.accounts())) == 1


def test_missing_configuration_and_login_are_found_without_a_request(broker, monkeypatch):
    b = broker()
    b.client._token["refresh_expires_at"] = 1
    with pytest.raises(BrokerError) as error:
        b.run(b.adapter.accounts())
    assert error.value.state is State.AUTH_EXPIRED and not error.value.sent
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "")
    with pytest.raises(BrokerError) as error:
        b.run(b.adapter.accounts())
    assert error.value.state is State.NOT_CONFIGURED and b.mock.requests == []


@pytest.mark.parametrize("body", [{"message": "maintenance"}, [1], "text", [{"hashValue": "X"}]])
def test_an_unexpected_answer_is_never_an_empty_account(broker, body):
    b = broker({NUMBERS: httpx.Response(200, json=body)})
    with pytest.raises(BrokerError) as error:
        b.run(b.adapter.accounts())
    assert error.value.state is State.PROVIDER_ERROR


# --- orders -------------------------------------------------------------------------------------------------------

def order(status="WORKING", order_id=1000200030004, legs=None, executions=None, **extra):
    row = {"orderId": order_id, "accountNumber": int(MARGIN), "status": status, "quantity": 100.0, "price": 187.5,
           "orderType": "LIMIT", "enteredTime": "2026-12-22T14:30:00+0000", "orderLegCollection": legs or [
               {"legId": 1, "instruction": "BUY", "quantity": 100.0,
                "instrument": {"assetType": "EQUITY", "symbol": "AAPL"}}], **extra}
    if executions is not None:
        row["orderActivityCollection"] = [{"activityType": "EXECUTION", "executionType": "FILL", "executionLegs": [
            {"legId": leg, "quantity": quantity, "price": price, "time": "2026-12-22T14:31:00+0000"}
            for leg, quantity, price in executions]}]
    return row


def read_orders(broker, rows, days=1, ahead=0):
    """``ahead``: what Schwab's answers say about our clock, in seconds."""
    b = broker({f"{ACCOUNTS}/{HASHES[MARGIN]}/orders": rows})

    async def read():
        margin, _ = await b.adapter.accounts()
        return await b.adapter.orders(margin.fingerprint, NOW - timedelta(days=days), NOW)

    with mock.patch.object(schwab_accounts, "_ahead", lambda response: None if ahead is None else timedelta(seconds=ahead)):
        return b, b.run(read())


@pytest.mark.parametrize("row, outcome, filled", [
    (order(filledQuantity=0.0, remainingQuantity=100.0), "working", 0),
    (order("FILLED", filledQuantity=100.0), "known", 100),
    (order("FILLED"), "known", 100),
    (order("FILLED", filledQuantity=60.0), "uncertain", None),
    (order("CANCELED", filledQuantity=0.0), "known", 0),
    (order("CANCELED", filledQuantity=40.0, executions=[(1, 25.0, 187.0), (1, 15.0, 188.0)]), "known", 40),
    (order("CANCELED", executions=[(1, 25.0, 187.0), (1, 15.0, 188.0)]), "known", 40),
    (order("CANCELED"), "uncertain", None),
    (order("CANCELED", executions=[]), "uncertain", None),
    (order("CANCELED", executions=[(1, None, 187.0)]), "uncertain", None),
    (order("CANCELED", filledQuantity=0.0, executions=[(1, 25.0, 187.0)]), "uncertain", None),
    (order("EXPIRED"), "uncertain", None), (order("REJECTED"), "uncertain", None),
    (order("REPLACED"), "uncertain", None), (order("REPLACED", filledQuantity=30.0), "known", 30),
    (order("PENDING_CANCEL", filledQuantity=10.0), "working", 10),
    (order("UNKNOWN"), "working", None), (order("AWAITING_SOMETHING_NEW"), "working", None),
    (order(None), "uncertain", None), (order("NOT_DOCUMENTED"), "uncertain", None),
    # any mismatch is uncertain, whatever the status
    (order("WORKING", filledQuantity=50.0, executions=[(1, 25.0, 187.0)]), "uncertain", None),
    (order("FILLED", filledQuantity=100.0, executions=[(1, 60.0, 187.0)]), "uncertain", None),
    (order("FILLED", filledQuantity=100.0, executions=[(1, 60.0, 187.0), (2, 40.0, 187.0)]), "uncertain", None),
])
def test_order_outcomes(broker, row, outcome, filled):
    _, page = read_orders(broker, [row])
    (found,) = page.rows
    assert (found.outcome, found.filled) == (outcome, filled) and page.complete


SPREAD = [{"legId": leg, "instruction": side, "quantity": size, "instrument": {
    "assetType": "OPTION", "symbol": f"SPY   261218C00{strike}000", "underlyingSymbol": "SPY"}}
    for leg, side, size, strike in ((1, "BUY_TO_OPEN", 2.0, 600), (2, "SELL_TO_OPEN", 2.0, 610))]


def without(rows, *names):
    return [{key: value for key, value in row.items() if key not in names} for row in rows]


def activity(**changes):
    row = {"activityType": "EXECUTION", "executionType": "FILL", "executionLegs": [
        {"legId": 1, "quantity": 100.0, "price": 187.0}], **changes}
    return {"orderActivityCollection": [row]}


@pytest.mark.parametrize("row", [
    order("FILLED", filledQuantity=150.0), order("CANCELED", filledQuantity=150.0),
    order("WORKING", filledQuantity=150.0), order("CANCELED", executions=[(1, 150.0, 187.0)]),
    order("FILLED", filledQuantity=0.0, quantity=None), order("FILLED", filledQuantity="n/a"),
    order("FILLED", filledQuantity=-1.0), order("FILLED", remainingQuantity="n/a"),
    order("FILLED", remainingQuantity=40.0), order("FILLED", filledQuantity=100.0, remainingQuantity=40.0),
    order("CANCELED", filledQuantity=0.0, remainingQuantity=60.0),
    order("CANCELED", filledQuantity=100.0, remainingQuantity=100.0),
    order("WORKING", filledQuantity=10.0, remainingQuantity=0.0),
    order("CANCELED", filledQuantity=40.0, remainingQuantity=-60.0),
    order("CANCELED", filledQuantity=0.0, executions=[(1, None, 187.0)]),
    order("CANCELED", filledQuantity=5.0, executions=[(1, 10.0, 187.0), (1, -5.0, 187.0)]),
    order("CANCELED", executions=[(1, 10.0, 187.0), (1, -5.0, 187.0)]),
    order("CANCELED", filledQuantity=0.0, executions=[(1, 0.0, 187.0)]),
    order("CANCELED", filledQuantity=0.0, executions=[]),
    order("FILLED", filledQuantity=100.0, **activity(executionLegs=None)),
    order("FILLED", filledQuantity=100.0, **activity(executionLegs=[{"legId": 1, "quantity": 100.0}, "x"])),
    order("FILLED", filledQuantity=100.0, orderActivityCollection={"activityType": "EXECUTION"}),
    order("FILLED", filledQuantity=100.0, orderActivityCollection=["x"]),
    # a spread whose legs cannot be told apart, or whose ratio is not stated
    order("CANCELED", legs=without(SPREAD, "legId"), quantity=2.0, **activity(executionLegs=[
        {"quantity": 1.0, "price": 3.0}, {"quantity": 1.0, "price": 1.0}])),
    order("CANCELED", legs=[SPREAD[0], {**SPREAD[1], "legId": 1}], quantity=2.0, executions=[(1, 1.0, 3.0), (1, 1.0, 1.0)]),
    order("CANCELED", legs=without(SPREAD, "quantity"), quantity=2.0, filledQuantity=1.0,
          executions=[(1, 1.0, 3.0), (2, 1.0, 1.0)]),
])
def test_a_contradictory_or_malformed_report_never_states_a_fill(broker, row):
    (found,) = read_orders(broker, [row])[1].rows
    assert (found.outcome, found.filled, found.partial) == ("uncertain", None, None)


def test_a_cancelled_order_with_nothing_left_open_is_not_a_contradiction(broker):
    """After a cancel, 0 remaining may mean that nothing is open any more."""
    (found,) = read_orders(broker, [order("CANCELED", filledQuantity=0.0, remainingQuantity=0.0)])[1].rows
    assert (found.outcome, found.filled, found.partial) == ("known", 0, False)


def test_partial_is_proven_by_executions_too(broker):
    (found,) = read_orders(broker, [order("CANCELED", executions=[(1, 40.0, 187.0)])])[1].rows
    assert (found.outcome, found.filled, found.partial) == ("known", 40, True)


def test_order_fields_and_fills(broker):
    b, page = read_orders(broker, [order("FILLED", filledQuantity=100.0,
                                         executions=[(1, 60.0, 187.0), (1, 40.0, 188.0)])])
    (found,) = page.rows
    assert (found.symbol, found.side, found.limit_price, found.average_fill_price) == ("AAPL", "BUY", D("187.5"), D("187.4"))
    assert [(fill.quantity, fill.price, fill.symbol) for fill in found.fills] == [(60, 187, "AAPL"), (40, 188, "AAPL")]
    assert found.entered_at == datetime(2026, 12, 22, 14, 30, tzinfo=UTC)
    assert found.broker_order_id == "1000200030004" and "1000200030004" not in repr(found) and MARGIN not in repr(found)


@pytest.mark.parametrize("status, filled, remaining, partial", [
    ("WORKING", 40.0, 60.0, True), ("CANCELED", 40.0, 60.0, True), ("FILLED", 100.0, 0.0, False),
    ("WORKING", 0.0, 100.0, False), ("CANCELED", None, 60.0, None), ("CANCELED", 40.0, None, True),
    ("CANCELED", 40.0, 0.0, True), ("CANCELED", 40.0, 70.0, None)])
def test_partial_depends_on_quantities_only(broker, status, filled, remaining, partial):
    _, page = read_orders(broker, [order(status, filledQuantity=filled, remainingQuantity=remaining)])
    assert page.rows[0].partial is partial and page.rows[0].remaining == remaining


def test_spread_fills_count_order_units(broker):
    legs = [{"legId": leg, "instruction": side, "quantity": size, "instrument": {
        "assetType": "OPTION", "symbol": f"SPY   261218C00{strike}000", "underlyingSymbol": "SPY"}}
        for leg, side, size, strike in ((1, "BUY_TO_OPEN", 2.0, 600), (2, "SELL_TO_OPEN", 4.0, 610))]
    _, page = read_orders(broker, [
        order("CANCELED", 11, legs, [(1, 1.0, 3.0), (2, 2.0, 1.0)], quantity=2.0),
        order("CANCELED", 12, legs, [(1, 1.0, 3.0)], quantity=2.0),
        order("FILLED", 13, legs, [(1, 2.0, 3.0), (2, 4.0, 1.0)], quantity=2.0, filledQuantity=2.0),
        order("FILLED", 14, legs, [(1, 2.0, 3.0), (2, 2.0, 1.0)], quantity=2.0, filledQuantity=2.0)])
    whole, broken, both, short = page.rows
    assert (both.outcome, both.filled, short.outcome, short.filled) == ("known", 2, "uncertain", None)
    assert (whole.outcome, whole.filled, whole.symbol, whole.side, len(whole.legs)) == ("known", 1, "SPY", None, 2)
    assert whole.average_fill_price is None and broken.outcome == "uncertain"


def test_resting_exits_inside_order_groups_are_listed(broker):
    stop = order(order_id=2, stopPrice=180.0, orderType="STOP", filledQuantity=0.0)
    target = order(order_id=3, filledQuantity=0.0)
    group = {"orderStrategyType": "OCO", "status": "WORKING", "childOrderStrategies": [stop, target]}
    _, page = read_orders(broker, [order("FILLED", 1, filledQuantity=100.0, childOrderStrategies=[group])])
    assert [(row.broker_order_id, row.outcome) for row in page.rows] == [("1", "known"), ("2", "working"), ("3", "working")]
    assert page.rows[1].stop_price == 180


def test_an_order_states_its_group_its_end_and_its_underlying(broker):
    """Only the orders of one OCO group share a group, and it is no raw id."""
    stop, target = (order(order_id=number, filledQuantity=0.0) for number in (2, 3))
    group = {"orderStrategyType": "OCO", "orderId": 9, "childOrderStrategies": [stop, target]}
    odd = [{"legId": 1, "instruction": "SELL_TO_CLOSE", "quantity": 1.0, "instrument": {
        "assetType": "OPTION", "symbol": "SPY1  270115C00600000", "underlyingSymbol": "SPY"}}]
    _, page = read_orders(broker, [
        order("FILLED", 1, filledQuantity=100.0, closeTime="2026-12-22T15:00:01+0000", childOrderStrategies=[group]),
        order(order_id=4, orderLegCollection=odd, quantity=1.0, filledQuantity=0.0)])
    parent, first, second, contract = page.rows
    assert first.group == second.group and len(first.group) == 64 and parent.group is contract.group is None
    assert parent.closed_at == datetime(2026, 12, 22, 15, 0, 1, tzinfo=UTC) and first.closed_at is None
    assert contract.underlying == "SPY" and parent.underlying is None


def test_long_ranges_are_read_in_windows_of_60_days_or_less(broker):
    assert schwab_accounts.SchwabAccounts.order_days == 180
    b, page = read_orders(broker, [order(filledQuantity=0.0)], days=180)
    sent = [request.url.params for request in b.mock.requests if request.url.path.endswith("/orders")]
    times = [(datetime.fromisoformat(p["fromEnteredTime"]), datetime.fromisoformat(p["toEnteredTime"])) for p in sent]
    assert len(times) == 4 and all(timedelta(0) < end - start <= timedelta(days=59) for start, end in times)
    assert times[0][0] == NOW - timedelta(days=180) and times[-1][1] == NOW
    assert all(left[1] == right[0] for left, right in itertools.pairwise(times[:3]))
    assert times[2][1] - times[3][0] == schwab_accounts.ORDER_HISTORY_TTL
    assert sent[0]["toEnteredTime"].endswith(".000Z") and len(page.rows) == 1     # the shared boundary is not doubled


@pytest.mark.parametrize("ahead, late", [(0, False), (30, False), (-1, True), (None, True)])
def test_a_list_does_not_end_at_a_now_that_may_be_too_early(broker, ahead, late):
    """While our clock is behind Schwab's, or may be, there can be orders from what is still the future here."""
    b, page = read_orders(broker, [order(filledQuantity=0.0)], ahead=ahead)
    ends = [datetime.fromisoformat(r.url.params["toEnteredTime"]) for r in b.mock.requests if r.url.path.endswith("/orders")]
    assert ends == [NOW, NOW + timedelta(days=1)][:1 + late] and page.complete and len(page.rows) == 1


@pytest.mark.parametrize("status, kept", [(400, True), (500, False)])
def test_schwab_may_refuse_an_end_that_is_later_than_now(broker, status, kept):
    """Then the list is not complete, so nothing is sold by it, and the page still shows the rest."""
    def answer(request):
        late = datetime.fromisoformat(request.url.params["toEnteredTime"]) > NOW
        return httpx.Response(status) if late else httpx.Response(200, json=[order(filledQuantity=0.0)])
    if kept:
        _, page = read_orders(broker, answer, ahead=None)
        assert len(page.rows) == 1 and not page.complete
    else:
        with pytest.raises(BrokerError):
            read_orders(broker, answer, ahead=None)


def test_a_full_page_is_reported_as_incomplete(broker, monkeypatch):
    monkeypatch.setattr("backend.brokers.schwab_accounts.MAX_ORDERS", 1)
    assert not read_orders(broker, [order()])[1].complete


def contradicts(status, total, filled, price):
    """Stricter than the paper rule on purpose: these reports contradict themselves. 100 stands for a contract count."""
    if filled is None:
        return False
    return (filled < 0 or total == 100 and filled % 1 != 0 or total is not None and filled > total
            or status == "filled" and (filled == 0 or total is not None and filled < total)
            or filled == 0 and bool(price))


def test_classify_follows_the_paper_rule_except_for_contradictions():
    """Same answer as venues.order_outcome for every documented Webull and Schwab status."""
    amounts, prices = (None, D(0), D(40), D(100), D(150), D("0.5"), D(-1)), (None, D(0), D(5))
    statuses = [*venues.TERMINAL_ORDER_STATUSES, "pending", "submitted"]
    for status, total, filled, price in itertools.product(statuses, (None, D(100), D("1.5")), amounts, prices):
        expected = venues.order_outcome({"status": status, "qty": total, "filled_qty": filled, "price": price})
        found = classify(status, total, filled, price, is_open=status in ("pending", "submitted"), infer_refusal=True,
                         whole=total == 100)
        wanted = ("uncertain", None) if contradicts(status, total, filled, price) else (expected.kind, expected.filled)
        assert found == wanted, (status, total, filled, price)
    assert not any(OPEN.fullmatch(status) for status in (*venues.TERMINAL_ORDER_STATUSES, "replaced", ""))


@pytest.mark.parametrize("args", [
    ("FILLED", D(10), D(15)), ("CANCELED", D(10), D(15)), ("FILLED", None, D(0)), ("CANCELED", D(100), D(0), D("187.5")),
    ("FAILED", D(100), D(0), D("187.5"))])
def test_classify_never_settles_a_contradiction(args):
    assert classify(*args, infer_refusal=True) == ("uncertain", None)


@pytest.mark.parametrize("status, filled, outcome", [
    ("PARTIAL_FILLED", D("0.25"), "working"), ("CANCELED", D("0.25"), "known"), ("FILLED", D(1), "known")])
def test_shares_and_coins_may_fill_in_fractions_but_contracts_may_not(status, filled, outcome):
    assert classify(status, D(1), filled, is_open=status not in ("CANCELED", "FILLED")) == (outcome, filled)
    whole = classify(status, D(1), filled, is_open=status not in ("CANCELED", "FILLED"), whole=True)
    assert whole == ((outcome, filled) if filled == 1 else ("uncertain", None))
    assert classify("FILLED", D("1.5"), whole=True) == ("uncertain", None)


def test_fractional_fills_depend_on_the_instrument(broker):
    option = [{"legId": 1, "instruction": "BUY_TO_OPEN", "quantity": 1.0, "instrument": SHORT_PUT["instrument"]}]
    rows = [order("CANCELED", 1, quantity=1.0, filledQuantity=0.25),
            order("CANCELED", 2, option, quantity=1.0, filledQuantity=0.25),
            order("CANCELED", 3, SPREAD, quantity=2.0, filledQuantity=0.5)]
    found = read_orders(broker, rows)[1].rows
    assert [(row.outcome, row.filled) for row in found] == [("known", D("0.25")), ("uncertain", None), ("uncertain", None)]


@pytest.mark.parametrize("kind, outcome, filled", [
    ("fill", "known", 100), ("FILL", "known", 100), (None, "known", 100), ("PARTIAL_FILL", "uncertain", None),
    ("CANCELED", "uncertain", None)])
def test_an_unknown_execution_type_is_never_ignored(broker, kind, outcome, filled):
    (found,) = read_orders(broker, [order("CANCELED", **activity(executionType=kind))])[1].rows
    assert (found.outcome, found.filled) == (outcome, filled)
    (found,) = read_orders(broker, [order("CANCELED", filledQuantity=0.0, **activity(executionType=kind))])[1].rows
    assert (found.outcome, found.filled) == ("uncertain", None)
    (found,) = read_orders(broker, [order("CANCELED", filledQuantity=0.0, **activity(activityType="ORDER_ACTION"))])[1].rows
    assert (found.outcome, found.filled) == ("known", 0)


def test_positions_carry_the_time_of_the_response_they_came_from(broker):
    b = broker()

    async def read():
        margin, _ = await b.adapter.accounts()
        return await b.adapter.balances(margin.fingerprint), await b.adapter.positions(margin.fingerprint)

    started = datetime.now(UTC)
    times = []
    b.mock.handler = lambda request: times.append(datetime.now(UTC)) or b.mock._coerce(b.mock._lookup(request))
    balances, positions = b.run(read())
    assert started <= positions.as_of == balances.as_of <= times[-1]        # stamped before the request was sent


@pytest.mark.parametrize("body", [{}, {"securitiesAccount": {"accountNumber": MARGIN, "currentBalances": {}}},
                                  account(MARGIN, {"somethingNew": 5}), account(MARGIN, {"liquidationValue": "n/a"})])
def test_a_response_without_any_balance_is_an_error(broker, body):
    b = broker({f"{ACCOUNTS}/{HASHES[MARGIN]}": httpx.Response(200, json=body)})

    async def read():
        margin, _ = await b.adapter.accounts()
        return await b.adapter.balances(margin.fingerprint)

    with pytest.raises(BrokerError) as error:
        b.run(read())
    assert error.value.state is State.PROVIDER_ERROR and "stated no balance" in str(error.value)


def test_the_login_tokens_are_registered_for_redaction(broker):
    b = broker({NUMBERS: (401, {}), "/v1/oauth/token": {
        "access_token": "ACCESS-2-LONG", "refresh_token": "REFRESH-2", "id_token": "IDTOKEN-2", "expires_in": 1800}})
    with pytest.raises(BrokerError):
        b.run(b.adapter.accounts())
    text = "ACCESS-1 REFRESH-1 ACCESS-2-LONG REFRESH-2 IDTOKEN-2"
    assert ai_router.outbound({"note": text})["note"] == " ".join(["[redacted]"] * 5)


def test_only_a_discovered_account_can_be_read(broker):
    """The adapter never looks accounts up by itself: that could bring a disconnected provider back."""
    b = broker()
    for read in (b.adapter.balances, b.adapter.positions, lambda f: b.adapter.orders(f, NOW - timedelta(days=1), NOW)):
        with pytest.raises(BrokerError) as error:
            b.run(read("0" * 64))
        assert not error.value.sent
    assert b.mock.requests == []


def test_a_normal_read_never_asks_for_the_data_of_other_accounts(broker):
    path = f"{ACCOUNTS}/{HASHES[MARGIN]}"
    b = broker({path: ROWS[0]})

    async def read():
        margin, cash = await b.adapter.accounts()
        await b.adapter.balances(margin.fingerprint)
        await b.adapter.positions(margin.fingerprint)
        return margin, b.adapter.describe(margin), b.adapter.describe(cash)

    listed, margin, cash = b.run(read())
    assert b.paths() == [NUMBERS, path]
    assert (listed.account_type, margin.account_type, cash.account_type) == ("unknown", "margin", "unknown")


@pytest.mark.parametrize("current, extra, wanted", [
    ({"maintenanceCall": 0, "regTCall": 0}, {"initialBalances": {"liquidationValue": 9000.5}}, (D("9000.5"), False, None)),
    ({"maintenanceCall": 0, "regTCall": -12.5}, {"isClosingOnlyRestricted": True}, (None, True, True)),
    ({"cashCall": 3}, {"isClosingOnlyRestricted": "no"}, (None, True, None)),
    ({"isInCall": True}, {"initialBalances": {"accountValue": 7}, "isClosingOnlyRestricted": False}, (D(7), True, False))])
def test_the_start_of_the_day_calls_and_restrictions(broker, current, extra, wanted):
    """What LIVE entries are checked against (Prompt 87 E-be). Anything not stated stays unknown."""
    b = broker({f"{ACCOUNTS}/{HASHES[MARGIN]}": account(MARGIN, current, **extra)})

    async def read():
        margin, _ = await b.adapter.accounts()
        return await b.adapter.balances(margin.fingerprint)
    balances = b.run(read())
    assert (balances.start_equity, balances.in_call, balances.closing_only) == wanted


@pytest.mark.parametrize("date, took, ahead", [
    ("Wed, 23 Dec 2026 15:00:00 GMT", 0, 0), ("Wed, 23 Dec 2026 14:59:59 GMT", 0, 0), ("Wed, 23 Dec 2026 14:59:50 GMT", 9, 0),
    ("Wed, 23 Dec 2026 14:59:50 GMT", 2, 7), ("Wed, 23 Dec 2026 15:00:30 GMT", 2, -30), ("Wed, 23 Dec 2026 15:00:00 -0000", 0, None),
    ("Wed, 32 Dec 2026 15:00:00 GMT", 0, None), ("soon", 0, None), ("", 0, None), (None, 0, None)])
def test_how_far_our_clock_is_ahead_of_schwabs(monkeypatch, date, took, ahead):
    """A slow answer and the missing fraction of a second are no difference. An unreadable date says nothing."""
    monkeypatch.setattr(schwab_accounts, "datetime", SimpleNamespace(now=lambda zone: NOW))
    response = SimpleNamespace(headers={} if date is None else {"Date": date}, elapsed=timedelta(seconds=took))
    found = schwab_accounts._ahead(response)
    assert found == (None if ahead is None else timedelta(seconds=ahead))
