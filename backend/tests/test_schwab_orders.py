"""The Schwab write transport (Prompt 87 E-be), mocked at the HTTP boundary and pointed at a host that does not exist."""
import asyncio
import json
import sys

import httpx2 as httpx
import pytest

from backend import schwab
from backend.brokers import schwab_orders as orders
from backend.brokers.identity import Identities

ORIGIN, HASH, NUMBER = "https://schwab.invalid", "A1B2C3D4E5F60718==", "87654321"
PLACE = "/trader/v1/accounts/A1B2C3D4E5F60718%3D%3D/orders"
ORDER = {"orderType": "LIMIT"}
INTENT = dict(instrument="AAPL", asset_type="equity", side="buy", quantity=3, order_type="limit", limit_price="190.5",
              stop_price=None, time_in_force="day")


class Client:
    """Stands in for the shared SchwabClient: the token source and the request budget."""

    def __init__(self):
        self.problem, self.renewed, self.limiter, self.waited = None, 0, self, 0

    async def access_token(self):
        if self.problem:
            raise self.problem
        return "TOKEN-ONE"

    async def acquire(self):
        self.waited += 1

    def invalidate_access(self):
        self.renewed += 1


@pytest.fixture
def desk(monkeypatch, tmp_path):
    ids, client, seen = Identities(tmp_path / "fingerprint.key"), Client(), []
    (fingerprint,) = ids.remember("schwab", [dict(id=NUMBER, number=NUMBER, hash=HASH)])
    monkeypatch.setattr(orders, "ORIGIN", ORIGIN)
    monkeypatch.setattr(orders, "GATEWAY", __name__)        # this module stands in for the gateway, with its lock 1 open
    monkeypatch.setattr(sys.modules[__name__], "LIVE_EXECUTION_ACTIVATION_ALLOWED", True, raising=False)

    class Desk:
        requests, key, identities = seen, fingerprint, ids
        shared = client

        def ask(self, what, *args, answer=None, **kwargs):
            def reply(request):
                seen.append(request)
                if isinstance(answer, Exception):
                    raise answer
                return answer or httpx.Response(201, headers={"Location": f"{ORIGIN}{PLACE}/123456789"})
            monkeypatch.setattr(orders, "_transport", httpx.MockTransport(reply))
            return asyncio.run(getattr(orders.SchwabOrders(ids, client), what)(*args, **kwargs))
    return Desk()


def test_the_origin_is_fixed():
    assert orders.ORIGIN == schwab.API_BASE == "https://api.schwabapi.com"
    assert orders._transport is None and orders.TIMEOUT_SECONDS == 30


def test_place_sends_one_exact_request(desk):
    receipt = desk.ask("place", desk.key, ORDER)
    assert (receipt.outcome, receipt.order_id, receipt.status) == ("accepted", "123456789", 201)
    assert "123456789" not in repr(receipt)
    (request,) = desk.requests
    assert request.method == "POST" and str(request.url) == ORIGIN + PLACE and json.loads(request.content) == ORDER
    assert request.headers["authorization"] == "Bearer TOKEN-ONE" and desk.shared.waited == 1


def test_cancel_and_preview_have_their_own_paths(desk):
    assert desk.ask("cancel", desk.key, "42", answer=httpx.Response(200)).outcome == "accepted"
    preview = desk.ask("preview", desk.key, ORDER, answer=httpx.Response(200, json={"orderValidationResult": {}}))
    assert preview.outcome == "accepted" and preview.body == {"orderValidationResult": {}}
    assert [(r.method, r.url.raw_path.decode()) for r in desk.requests] == [
        ("DELETE", PLACE + "/42"), ("POST", PLACE.removesuffix("orders") + "previewOrder")]


@pytest.mark.parametrize("answer, expected", [
    (None, "accepted"), (httpx.Response(400), "refused"), (httpx.Response(201), "unknown"),
    (httpx.ConnectTimeout("mock"), "unsent"), (httpx.ReadTimeout("mock"), "unknown"),
])
def test_replace_sends_one_request_and_parses_the_replacement_id(desk, answer, expected):
    receipt = desk.ask("replace", desk.key, "42", ORDER, answer=answer)
    request, = desk.requests
    assert request.method == "PUT" and request.url.raw_path.decode() == PLACE + "/42"
    assert receipt.outcome == expected and receipt.order_id == ("123456789" if expected == "accepted" else None)


def test_replace_runs_preflight_after_the_limiter_and_can_refuse_without_http(desk):
    def closed():
        assert desk.shared.waited == 1
        return "The switch was pulled."

    receipt = desk.ask("replace", desk.key, "42", ORDER, preflight_check=closed)
    assert receipt.outcome == "unsent" and not desk.requests


@pytest.mark.parametrize("order_id", ["", None, "1/../2", "1?x", "abc", "1\n"])
def test_a_strange_order_id_is_never_put_in_a_path(desk, order_id):
    assert desk.ask("cancel", desk.key, order_id).outcome == "unsent" and desk.requests == []


@pytest.mark.parametrize("location", [
    None, "", f"{ORIGIN}{PLACE}/", f"{ORIGIN}{PLACE}/12x", f"https://other.invalid{PLACE}/1", f"{ORIGIN}/trader/v1/accounts/B/orders/1",
    f"{ORIGIN}{PLACE}/1/2", f"{ORIGIN}{PLACE}/1?a=b"])
def test_without_a_readable_location_the_outcome_is_unknown(desk, location):
    answer = httpx.Response(201, headers={} if location is None else {"Location": location})
    receipt = desk.ask("place", desk.key, ORDER, answer=answer)
    assert (receipt.outcome, receipt.order_id) == ("unknown", None) and len(desk.requests) == 1


@pytest.mark.parametrize("answer, outcome", [
    (httpx.Response(400), "refused"), (httpx.Response(401), "refused"), (httpx.Response(403), "refused"),
    (httpx.Response(404), "refused"), (httpx.Response(429), "refused"), (httpx.Response(408), "unknown"),
    (httpx.Response(409), "unknown"), (httpx.Response(500), "unknown"), (httpx.Response(504), "unknown"),
    (httpx.Response(307, headers={"Location": "https://elsewhere.invalid/"}), "unknown"),
    (httpx.ReadTimeout("x"), "unknown"), (httpx.WriteTimeout("x"), "unknown"), (httpx.RemoteProtocolError("x"), "unknown"),
    (httpx.ReadError("x"), "unknown"), (TimeoutError(), "unknown"), (httpx.ConnectError("x"), "unsent"),
    (httpx.ConnectTimeout("x"), "unsent")])
def test_one_attempt_whatever_happens(desk, answer, outcome):
    assert desk.ask("place", desk.key, ORDER, answer=answer).outcome == outcome
    assert len(desk.requests) == 1
    assert desk.shared.renewed == (1 if getattr(answer, "status_code", 0) == 401 else 0)


def test_a_slow_answer_ends_after_the_timeout(desk, monkeypatch):
    monkeypatch.setattr(orders, "TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        desk.requests.append(request)
        await asyncio.sleep(5)
    monkeypatch.setattr(orders, "_transport", httpx.MockTransport(slow))
    receipt = asyncio.run(orders.SchwabOrders(desk.identities, desk.shared).place(desk.key, ORDER))
    assert receipt.outcome == "unknown" and len(desk.requests) == 1


def test_without_a_token_or_an_account_nothing_leaves(desk):
    desk.shared.problem = schwab.SchwabError("Schwab login required.", 401)
    assert desk.ask("place", desk.key, ORDER).outcome == "unsent"
    desk.shared.problem = None
    assert desk.ask("place", "0" * 64, ORDER).outcome == "unsent"
    desk.identities.remember("schwab", [dict(id=NUMBER, number=NUMBER, hash=None)])
    assert desk.ask("place", desk.key, ORDER).outcome == "unsent" and desk.requests == []


def test_refusals_are_shown_redacted_and_the_correlation_id_is_logged(desk, caplog):
    caplog.set_level("DEBUG")
    body = {"message": f"Order for {NUMBER} refused", "errors": [{"detail": "x" * 500}, {"title": "Second"}, 5]}
    receipt = desk.ask("place", desk.key, ORDER, answer=httpx.Response(400, json=body, headers={"Schwab-Client-CorrelId": "ab-12"}))
    assert NUMBER not in receipt.message and "Second" in receipt.message and len(receipt.message) < 300
    assert receipt.correl_id == "ab-12" and "ab-12" in caplog.text
    receipt = desk.ask("place", desk.key, ORDER, answer=httpx.Response(400, headers={"Schwab-Client-CorrelId": "a b\tc"}))
    assert receipt.correl_id is None
    for secret in (HASH, "A1B2C3D4E5F60718", NUMBER, "TOKEN-ONE"):
        assert secret not in caplog.text


@pytest.mark.parametrize("changes, wanted", [
    ({}, dict(orderType="LIMIT", price="190.50", duration="DAY", instruction="BUY", symbol="AAPL")),
    (dict(side="sell", order_type="stop", limit_price=None, stop_price="180", time_in_force="gtc"),
     dict(orderType="STOP", stopPrice="180.00", duration="GOOD_TILL_CANCEL", instruction="SELL", symbol="AAPL")),
    (dict(side="sell", order_type="stop_limit", limit_price="0.1234", stop_price="0.2"),
     dict(orderType="STOP_LIMIT", price="0.1234", stopPrice="0.2000", duration="DAY", instruction="SELL", symbol="AAPL")),
    (dict(instrument="SPY270115C00600000", asset_type="option", limit_price="0.05"),
     dict(orderType="LIMIT", price="0.05", duration="DAY", instruction="BUY_TO_OPEN", symbol="SPY   270115C00600000")),
    (dict(instrument="SPY270115C00600000", asset_type="option", side="sell", order_type="market", limit_price=None),
     dict(orderType="MARKET", duration="DAY", instruction="SELL_TO_CLOSE", symbol="SPY   270115C00600000"))])
def test_the_order_is_built_from_the_intent(changes, wanted):
    intent = {**INTENT, **changes}
    built = orders.order_json(intent)
    leg = built.pop("orderLegCollection")[0]
    assert (built.pop("session"), built.pop("orderStrategyType"), built.pop("complexOrderStrategyType")) == ("NORMAL", "SINGLE", "NONE")
    assert {**built, "instruction": leg["instruction"], "symbol": leg["instrument"]["symbol"]} == wanted
    assert leg["quantity"] == 3 and leg["instrument"]["assetType"] == intent["asset_type"].upper()


def test_there_is_no_instruction_that_opens_a_short_position():
    assert set(orders.INSTRUCTIONS.values()) == {"BUY", "SELL", "BUY_TO_OPEN", "SELL_TO_CLOSE"}


@pytest.mark.parametrize("body, wanted", [
    (None, ([], [])), ({"orderValidationResult": []}, ([], [])), ({"orderValidationResult": {"rejects": "x"}}, ([], [])),
    ({"orderValidationResult": {"rejects": [{}], "warns": [{"message": "A"}], "alerts": [{"activityMessage": "B"}]}},
     (["No reason given."], ["A", "B"]))])
def test_preview_answers_of_any_shape_are_read(body, wanted):
    assert orders.preview_messages(body) == wanted


@pytest.mark.parametrize("hashed", ["..", ".", "a/b", "a?b", "a%2e", "é", "a b"])
def test_a_strange_account_hash_is_never_put_in_a_path(desk, hashed):
    """L1: ``..`` would name another resource."""
    key, = desk.identities.remember("schwab", [dict(id="x", number="x", hash=hashed)])
    for call in (("place", key, ORDER), ("cancel", key, "1"), ("preview", key, ORDER)):
        assert desk.ask(*call).outcome == "unsent"
    assert desk.requests == []


@pytest.mark.parametrize("quoted", ["%3D%3D", "%3d%3d", "=="])
def test_the_location_may_quote_the_hash_in_its_own_way(desk, quoted):
    """L5.4, and the correlation id may hold dots."""
    place = PLACE.replace("%3D%3D", quoted)
    receipt = desk.ask("place", desk.key, ORDER, answer=httpx.Response(201, headers={
        "Location": f"{ORIGIN}{place}/42", "Schwab-Client-CorrelId": "a.b_c-1"}))
    assert (receipt.outcome, receipt.order_id, receipt.correl_id) == ("accepted", "42", "a.b_c-1")
