"""The Webull write transport (Prompt 87), mocked at the HTTP boundary and pointed at a host that does not exist. The live
gateway refuses every Webull account, so nothing reaches this code in the app."""
import asyncio
import base64
from hashlib import sha256
import hmac
import json
import sys
from urllib.parse import quote

import httpx2 as httpx
import pytest

from backend import settings, webull
from backend.brokers import webull_live, webull_orders as orders
from backend.brokers.identity import Identities

HOST, ACCOUNT, NUMBER = "webull.invalid", "LOJTESTACCOUNT0000000ISA", "10010048"
KEY, SECRET, TOKEN = "live-app-key-1", "live-app-secret-1", "0123456789abcdef0123456789abcdef"
INTENT = "0123456789abcdef0123456789abcdee"
BUY = dict(instrument="AAPL", asset_type="equity", side="buy", quantity=3, order_type="limit", limit_price="190.5",
           stop_price=None, time_in_force="day")
CALL = dict(BUY, instrument="SPY270115C00600000", asset_type="option", limit_price="0.05")
TAKEN = {"client_order_id": INTENT, "order_id": "80HG7CPSFDPCAL3TP66LKBAS69"}


@pytest.fixture
def desk(monkeypatch, tmp_path):
    ids, seen = Identities(tmp_path / "fingerprint.key"), []
    (fingerprint,) = ids.remember("webull", [dict(id=ACCOUNT, number=NUMBER)])
    monkeypatch.setattr(orders, "HOST", HOST)
    monkeypatch.setattr(orders, "_limiters", {})
    monkeypatch.setattr(orders, "GATEWAY", __name__)        # this module stands in for the gateway, with its lock 1 open
    monkeypatch.setattr(sys.modules[__name__], "LIVE_EXECUTION_ACTIVATION_ALLOWED", True, raising=False)
    for name, value in dict(WEBULL_LIVE_READ_ENABLED="1", WEBULL_LIVE_APP_KEY=KEY, WEBULL_LIVE_APP_SECRET=SECRET).items():
        monkeypatch.setenv(name, value)
    for name in ("WEBULL_API_KEY", "WEBULL_API_SECRET", "WEBULL_PAPER_API_KEY", "WEBULL_PAPER_API_SECRET"):
        monkeypatch.setenv(name, "must-not-be-used")
    path = settings.ENV_FILE.parent / webull_live.DEFAULT_TOKEN_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"token": TOKEN}))

    class Desk:
        requests, key, identities, token_file = seen, fingerprint, ids, path

        def ask(self, what, *args, answer=None):
            def reply(request):
                seen.append(request)
                if isinstance(answer, Exception):
                    raise answer
                return answer or httpx.Response(200, json=TAKEN)
            monkeypatch.setattr(orders, "_transport", httpx.MockTransport(reply))
            return asyncio.run(getattr(orders.WebullOrders(ids), what)(*args))

        def place(self, intent=BUY, **options):
            return self.ask("place", fingerprint, orders.order_json(intent), INTENT, **options)
    return Desk()


def test_the_host_is_the_production_host_and_nothing_replaces_it():
    assert orders.HOST == webull.HOST == "api.webull.com" and orders._transport is None


def test_place_sends_one_exact_signed_request(desk):
    receipt = desk.place()
    assert (receipt.outcome, receipt.order_id, receipt.status) == ("accepted", TAKEN["order_id"], 200)
    assert TAKEN["order_id"] not in repr(receipt)
    (request,) = desk.requests
    assert request.method == "POST" and str(request.url) == f"https://{HOST}/trading/orders/place"
    assert json.loads(request.content) == {"account_id": ACCOUNT, "new_orders": [{
        "client_order_id": INTENT, "combo_type": "NORMAL", "entrust_type": "QTY", "instrument_type": "EQUITY", "market": "US",
        "symbol": "AAPL", "side": "BUY", "quantity": "3", "order_type": "LIMIT", "limit_price": "190.50",
        "time_in_force": "DAY", "support_trading_session": "CORE"}]}
    assert request.headers["x-app-key"] == KEY and request.headers["x-access-token"] == TOKEN
    assert "must-not-be-used" not in str(request.headers.raw) and SECRET not in str(request.headers.raw)


def test_the_signature_covers_the_very_bytes_that_are_sent(desk):
    """Webull's documentation, step by step: a body that is written again after signing is an invalid token there."""
    desk.place()
    (request,) = desk.requests
    signed = {name: request.headers[name] for name in ("host", "x-app-key", "x-timestamp", "x-signature-algorithm",
                                                       "x-signature-version", "x-signature-nonce")}
    pairs = "&".join(f"{name}={value}" for name, value in sorted(signed.items()))
    wanted = quote(f"/trading/orders/place&{pairs}&{sha256(request.content).hexdigest().upper()}", safe="")
    digest = hmac.new(f"{SECRET}&".encode(), wanted.encode(), sha256).digest()
    assert request.headers["x-signature"] == base64.b64encode(digest).decode() and b": " not in request.content


def test_cancel_and_preview_have_their_own_paths(desk):
    assert desk.ask("cancel", desk.key, INTENT).outcome == "accepted"
    estimate = {"estimated_cost": "571.50", "estimated_transaction_fee": "0.01"}
    preview = desk.ask("preview", desk.key, orders.order_json(BUY), answer=httpx.Response(200, json=estimate))
    assert (preview.outcome, preview.body) == ("accepted", estimate)
    cancel, asked = desk.requests
    assert (cancel.url.path, json.loads(cancel.content)) == ("/trading/orders/cancel", {"account_id": ACCOUNT, "client_order_id": INTENT})
    used = json.loads(asked.content)["new_orders"][0]["client_order_id"]
    assert asked.url.path == "/trading/orders/preview" and len(used) == 32 and used != INTENT


def test_replace_preserves_the_third_strike_decimal(desk):
    modified = orders.order_json(dict(CALL, instrument="SPY270115C00600125"))
    assert desk.ask("replace", desk.key, modified, INTENT).outcome == "accepted"
    request, = desk.requests
    assert request.method == "POST" and request.url.path == "/trading/orders/replace"
    replaced, = json.loads(request.content)["modify_orders"]
    assert replaced["client_order_id"] == INTENT and replaced["legs"][0]["strike_price"] == "600.125"


@pytest.mark.parametrize("changes, wanted", [
    (dict(side="sell", order_type="stop", limit_price=None, stop_price="180", time_in_force="gtc"),
     dict(side="SELL", order_type="STOP_LOSS", stop_price="180.00", time_in_force="GTC")),
    (dict(side="sell", order_type="stop_limit", limit_price="0.1234", stop_price="0.2"),
     dict(side="SELL", order_type="STOP_LOSS_LIMIT", limit_price="0.1234", stop_price="0.2000", time_in_force="DAY")),
    (dict(order_type="market", limit_price=None), dict(side="BUY", order_type="MARKET", time_in_force="DAY"))])
def test_a_stock_order_is_built_from_the_intent(changes, wanted):
    built = orders.order_json({**BUY, **changes})
    fixed = dict(combo_type="NORMAL", entrust_type="QTY", instrument_type="EQUITY", market="US", symbol="AAPL", quantity="3",
                 support_trading_session="CORE")
    assert built == {**fixed, **wanted}


@pytest.mark.parametrize("side, effect", [("buy", "BUY_TO_OPEN"), ("sell", "SELL_TO_CLOSE")])
def test_an_option_order_names_its_contract_and_what_it_does(side, effect):
    built = orders.order_json({**CALL, "side": side})
    assert (built["symbol"], built["option_strategy"], built["position_intent"], built["limit_price"]) == ("SPY", "SINGLE", effect, "0.05")
    assert built["legs"] == [dict(side=side.upper(), quantity="3", market="US", instrument_type="OPTION", symbol="SPY",
                                  strike_price="600.00", option_expire_date="2027-01-15", option_type="CALL")]
    assert set(orders.INTENTS.values()) == {"BUY_TO_OPEN", "SELL_TO_CLOSE"}     # nothing opens a short position


@pytest.mark.parametrize("changes, why", [
    (dict(order_type="market", limit_price=None), "no market orders for options"),
    (dict(side="sell", order_type="stop", limit_price=None, stop_price="0.02", time_in_force="gtc"), "for one day only"),
    (dict(instrument="SPXW270115C06000000"), "cannot name this contract"), (dict(instrument="SPX270115C06000000"), "cannot name this contract"),
    (dict(instrument="SPY1270115C00600000"), "cannot name this contract"), (dict(instrument="SPY"), "cannot name this contract")])
def test_an_option_order_that_webull_may_not_take_is_never_built(changes, why):
    assert why in orders.unsupported({**CALL, **changes})
    with pytest.raises(ValueError, match=why):
        orders.order_json({**CALL, **changes})
    assert orders.unsupported(BUY) is orders.unsupported(CALL) is None


@pytest.mark.parametrize("answer, outcome", [
    (httpx.Response(400), "refused"), (httpx.Response(401), "refused"), (httpx.Response(403), "refused"), (httpx.Response(404), "refused"),
    (httpx.Response(417), "refused"), (httpx.Response(429), "refused"), (httpx.Response(408), "unknown"), (httpx.Response(409), "unknown"),
    (httpx.Response(500, json={"error_code": "SYSTEM_ERROR"}), "unknown"), (httpx.Response(504), "unknown"),
    (httpx.Response(202, json=TAKEN), "unknown"), (httpx.Response(307, headers={"Location": "https://elsewhere.invalid/"}), "unknown"),
    (httpx.ReadTimeout("x"), "unknown"), (httpx.WriteTimeout("x"), "unknown"), (httpx.RemoteProtocolError("x"), "unknown"),
    (httpx.ReadError("x"), "unknown"), (TimeoutError(), "unknown"), (httpx.ConnectError("x"), "unsent"), (httpx.ConnectTimeout("x"), "unsent")])
def test_one_attempt_whatever_happens(desk, answer, outcome):
    assert desk.place(answer=answer).outcome == outcome and len(desk.requests) == 1


@pytest.mark.parametrize("body", [
    None, b"", b"not json", [TAKEN], {}, {"client_order_id": INTENT}, {"order_id": "X1"}, {**TAKEN, "client_order_id": "0" * 32},
    {"error_code": "SOMETHING", "message": "odd"}])
def test_an_answer_that_does_not_name_the_order_is_unknown(desk, body):
    answer = httpx.Response(200, content=body or b"") if body is None or isinstance(body, bytes) else httpx.Response(200, json=body)
    receipt = desk.place(answer=answer)
    assert (receipt.outcome, receipt.order_id) == ("unknown", None)


@pytest.mark.parametrize("message, outcome", [
    ("Duplicate client_order_id", "unknown"), ("The order already exists", "unknown"), ("Repeated request", "unknown"),
    ("Insufficient buying power", "refused"), ("The symbol does not exist", "refused")])
def test_an_order_that_webull_may_already_have_is_never_called_refused(desk, message, outcome):
    """It is not documented what a second order with the same id leads to. The first one could be working."""
    receipt = desk.place(answer=httpx.Response(417, json={"error_code": "OPENAPI_PARAM_ERR", "message": message}))
    assert receipt.outcome == outcome and message in receipt.message


def test_a_cancel_of_an_order_webull_does_not_have_is_refused(desk):
    answer = httpx.Response(417, json={"error_code": "OPENAPI_PARAM_ERR", "message": "Order not present."})
    assert desk.ask("cancel", desk.key, INTENT, answer=answer).outcome == "refused"
    assert desk.ask("cancel", desk.key, INTENT, answer=httpx.Response(200, json={**TAKEN, "client_order_id": "0" * 32})).outcome == "unknown"


def test_a_slow_answer_ends_after_the_timeout(desk, monkeypatch):
    monkeypatch.setattr(orders, "TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        desk.requests.append(request)
        await asyncio.sleep(5)
    monkeypatch.setattr(orders, "_transport", httpx.MockTransport(slow))
    receipt = asyncio.run(orders.WebullOrders(desk.identities).place(desk.key, orders.order_json(BUY), INTENT))
    assert receipt.outcome == "unknown" and len(desk.requests) == 1


@pytest.mark.parametrize("reference", ["", None, "abc", INTENT.upper(), INTENT + "0", INTENT[:-1] + "\n", "../" + INTENT])
def test_without_a_usable_id_nothing_leaves(desk, reference):
    assert desk.ask("place", desk.key, orders.order_json(BUY), reference).outcome == "unsent"
    assert desk.ask("cancel", desk.key, reference).outcome == "unsent" and desk.requests == []


@pytest.mark.parametrize("missing", ["reading", "key", "token", "account"])
def test_without_a_login_or_an_account_nothing_leaves(desk, monkeypatch, missing):
    if missing == "token":
        desk.token_file.unlink()
    elif missing == "account":
        desk.identities.forget("webull")
    else:
        monkeypatch.setenv({"reading": "WEBULL_LIVE_READ_ENABLED", "key": "WEBULL_LIVE_APP_KEY"}[missing], "")
    assert desk.place().outcome == "unsent" and desk.requests == []


def test_a_used_up_budget_sends_nothing(desk, monkeypatch):
    monkeypatch.setattr(orders, "RATES", {**orders.RATES, orders.PLACE: (1, 3600.0)})
    assert desk.place().outcome == "accepted"
    receipt = desk.place()
    assert (receipt.outcome, receipt.message) == ("unsent", "The Webull request budget is used up.") and len(desk.requests) == 1
    assert desk.ask("cancel", desk.key, INTENT).outcome == "accepted"        # an exit has a budget of its own


@pytest.mark.parametrize("value", [False, None, 1, "True"])
def test_lock_1_stops_every_request(desk, monkeypatch, value):
    monkeypatch.setattr(sys.modules[__name__], "LIVE_EXECUTION_ACTIVATION_ALLOWED", value)
    for call in (("place", desk.key, orders.order_json(BUY), INTENT), ("cancel", desk.key, INTENT), ("preview", desk.key, orders.order_json(BUY))):
        receipt = desk.ask(*call)
        assert (receipt.outcome, receipt.message) == ("unsent", "Live execution is locked in the code.")
    assert desk.requests == []


def test_only_the_gateway_can_make_one(desk, monkeypatch):
    monkeypatch.setattr(orders, "GATEWAY", "backend.live_execution")
    with pytest.raises(RuntimeError, match="Only the live execution gateway"):
        orders.WebullOrders(desk.identities)


def test_refusals_are_shown_redacted_and_no_secret_is_logged(desk, caplog):
    caplog.set_level("DEBUG")
    receipt = desk.place(answer=httpx.Response(417, json={"error_code": "NO", "message": f"account {ACCOUNT} {NUMBER} {TOKEN} " + "x" * 500}))
    desk.place()
    for secret in (ACCOUNT, NUMBER, TOKEN, KEY, SECRET, TAKEN["order_id"]):
        assert secret not in receipt.message and secret not in caplog.text
    assert receipt.message.startswith("Webull refused the request (417): NO; account") and len(receipt.message) < 300
