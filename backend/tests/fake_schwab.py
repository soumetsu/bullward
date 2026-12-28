"""A Schwab account behind mocked HTTP transports, for the LIVE execution tests. Reads go through the app's real client to
the real (GET-only) paths; writes go to a host that does not exist, so the production trap of conftest stays untouched."""
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
import json
import re
import time

import httpx2 as httpx

from backend import schwab

ORIGIN = "https://schwab.invalid"
NUMBER, HASH = "87654321", "A1B2C3D4E5F60718293A4B5C6D7E8F90"
ACCOUNT = f"/trader/v1/accounts/{HASH}"
OPEN = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)        # Wednesday, 10:00 ET
CALL, TODAY = "SPY270115C00600000", "SPY261223C00600000"


class Clock:
    """Runs on from a chosen moment, so that later is always later."""

    def __init__(self, start=OPEN):
        self.set(start)

    jumped = 0

    def set(self, start):
        self.start, self.zero = start, time.monotonic()

    def jump(self, seconds):
        """The wall clock is set to another time. No time passes."""
        self.jumped += seconds
        self.advance(seconds)

    def elapsed(self):
        """A monotonic clock: it does not notice a jump."""
        return self.now().timestamp() - self.jumped

    def advance(self, seconds):
        self.start += timedelta(seconds=seconds)

    def now(self):
        return self.start + timedelta(seconds=time.monotonic() - self.zero)

    def text(self, ago=0):
        """As Schwab writes a time."""
        return (self.now() - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%S+0000")

    def ms(self, ago=0.2):
        return int((self.now() - timedelta(seconds=ago)).timestamp() * 1000)


def stock(symbol="AAPL", quantity=100, value=19000.0, day=0.0):
    return {"longQuantity": quantity, "shortQuantity": 0, "marketValue": value, "currentDayProfitLoss": day,
            "instrument": {"assetType": "EQUITY", "symbol": symbol}}


def contract(symbol=CALL, quantity=2, value=1000.0, day=0.0):
    return {"longQuantity": quantity, "shortQuantity": 0, "marketValue": value, "currentDayProfitLoss": day,
            "instrument": {"assetType": "OPTION", "symbol": schwab.to_schwab_symbol(symbol), "underlyingSymbol": symbol[:3]}}


class FakeSchwab:
    def __init__(self, clock):
        self.clock, self.kind = clock, "MARGIN"
        self.current = {"liquidationValue": 100000.0, "cashBalance": 50000.0, "buyingPower": 50000.0,
                        "optionBuyingPower": 50000.0, "maintenanceCall": 0}
        self.initial = {"liquidationValue": 100000.0}
        self.extra = {"isClosingOnlyRestricted": False}
        self.positions, self.orders = [stock()], []
        self.quotes = {"AAPL": dict(bidPrice=190.0, askPrice=190.02), "SPY": dict(bidPrice=600.0, askPrice=600.02),
                       CALL: dict(bidPrice=5.0, askPrice=5.1, openInterest=5000),
                       TODAY: dict(bidPrice=1.0, askPrice=1.02, openInterest=5000)}
        self.hook = None        # called with each read before it is answered
        self.ahead = 0          # seconds that our clock is ahead of Schwab's, or None: its answers have no Date
        self.reads, self.writes, self.next_id, self.broken = [], [], 7000000001, set()
        self.place, self.cancel, self.preview = self.accept, self.cancelled, lambda order: httpx.Response(200, json={})
        self.replace = self.replaced

    # ----- reads

    def read(self, request):
        response = self.answer(request)
        if self.ahead is not None:
            response.headers["Date"] = format_datetime(self.clock.now() - timedelta(seconds=self.ahead), usegmt=True)
        return response

    def latest_order_window(self, request):
        """Identify the last page of a current, clock-aligned account snapshot."""
        return (request.url.path == ACCOUNT + "/orders"
                and datetime.fromisoformat(request.url.params["toEnteredTime"]) >= self.clock.now() - timedelta(seconds=3))

    def answer(self, request):
        path = request.url.path
        if self.hook:
            self.hook(request)
        if path == "/v1/oauth/token":
            return httpx.Response(200, json={"access_token": "ACCESS-TOKEN-2", "expires_in": 1800})
        assert request.method == "GET", request.method
        self.reads.append(path)
        if path in self.broken:
            return httpx.Response(500)
        if path.endswith("/accountNumbers"):
            return httpx.Response(200, json=[{"accountNumber": NUMBER, "hashValue": HASH}])
        if path == ACCOUNT:
            body = {"type": self.kind, "accountNumber": NUMBER, "currentBalances": self.current,
                    "initialBalances": self.initial, **self.extra}
            if self.positions is not None:
                body["positions"] = self.positions
            return httpx.Response(200, json={"securitiesAccount": body})
        if path == ACCOUNT + "/orders":
            since = datetime.fromisoformat(request.url.params["fromEnteredTime"])
            until = datetime.fromisoformat(request.url.params["toEnteredTime"])
            return httpx.Response(200, json=[order for order in self.orders
                                            if since <= datetime.fromisoformat(order.get("enteredTime", since.isoformat())) <= until])
        if path == "/marketdata/v1/quotes":
            names = [schwab.compact_symbol(name) for name in request.url.params["symbols"].split(",")]
            return httpx.Response(200, json={name: self.quote(name) for name in names if name in self.quotes})
        return httpx.Response(404, json={})

    def quote(self, name):
        stamp = self.clock.ms()
        return {"symbol": schwab.to_schwab_symbol(name), "assetMainType": "OPTION" if len(name) > 10 else "EQUITY",
                "realtime": True, "quote": {"bidSize": 50, "askSize": 50, "totalVolume": 100000, "quoteTime": stamp,
                                            "tradeTime": stamp, "lastPrice": 1.0, **self.quotes[name]}}

    # ----- writes

    def write(self, request):
        body = json.loads(request.content) if request.content else None
        self.writes.append((request.method, request.url.path, body))
        assert str(request.url).startswith(ORIGIN)
        if request.method == "DELETE":
            reply = self.cancel(re.search(r"/orders/(\d+)$", request.url.path)[1])
        elif request.method == "PUT":
            reply = self.replace(re.search(r"/orders/(\d+)$", request.url.path)[1], body)
        elif request.url.path.endswith("/previewOrder"):
            reply = self.preview(body)
        else:
            reply = self.place(body)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def rest(self, order, **changes):
        """The order as Schwab lists it. Returns its id."""
        self.next_id += 1
        leg = {"legId": 1, **order["orderLegCollection"][0]}
        quantity = leg["quantity"]
        self.orders.append({"orderId": self.next_id, "status": "WORKING", "quantity": quantity, "filledQuantity": 0,
                            "remainingQuantity": quantity, "enteredTime": self.clock.now().strftime("%Y-%m-%dT%H:%M:%S+0000"),
                            **order, "orderLegCollection": [leg], **changes})
        return str(self.next_id)

    def accept(self, order, **changes):
        return httpx.Response(201, headers={"Location": f"{ORIGIN}{ACCOUNT}/orders/{self.rest(order, **changes)}",
                                            "Schwab-Client-CorrelId": "corr-1"})

    def filled(self, order):
        return self.accept(order, **self.fill(order["orderLegCollection"][0]["quantity"]))

    @staticmethod
    def fill(quantity, price=190.02, time=None):
        return {"status": "FILLED", "filledQuantity": quantity, "remainingQuantity": 0, "orderActivityCollection": [
            {"activityType": "EXECUTION", "executionType": "FILL",
             "executionLegs": [{"legId": 1, "quantity": quantity, "price": price, **({"time": time} if time else {})}]}]}

    def cancelled(self, order_id):
        self.order(order_id).update(status="CANCELED", remainingQuantity=0)
        return httpx.Response(200)

    def replaced(self, order_id, order):
        self.order(order_id).update(status="REPLACED", remainingQuantity=0)
        return self.accept(order)

    def order(self, order_id):
        return next(order for order in self.orders if str(order["orderId"]) == str(order_id))

    def placed(self):
        return [body for method, path, body in self.writes if method == "POST" and path.endswith("/orders")]


def order(instruction="BUY", symbol="AAPL", quantity=5, kind="LIMIT", price="180.00", stop=None, duration="DAY"):
    """An order entered at Schwab itself."""
    return {"orderType": kind, "duration": duration, **({"price": price} if price else {}),
            **({"stopPrice": stop} if stop else {}), "orderLegCollection": [{
                "instruction": instruction, "quantity": quantity, "instrument": {
                    "symbol": schwab.to_schwab_symbol(symbol), "assetType": "OPTION" if len(symbol) > 10 else "EQUITY"}}]}
