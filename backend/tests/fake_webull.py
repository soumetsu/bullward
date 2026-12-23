"""An in-memory Webull paper account for venue tests: patch it over ``venues.sandbox``. No network."""

from hashlib import sha256
import json

from backend import venues, webull
from backend.paper import transaction

KEY = "fixture-account"


class FakeWebull:
    def __init__(self, cash="25000"):
        self.cash = cash
        self.shares = {}          # code -> (quantity, last price)
        self.orders = {}          # ref -> order row
        self.calls = []
        self.fail = {}            # path -> WebullError raised (once per entry in the list)
        self.now = None

    def link(self, db, book="live"):
        venues._account_keys.clear()
        with transaction(db) as c:
            c.execute("INSERT OR REPLACE INTO sandbox_book VALUES (?,?,'{}')", (book, sha256(KEY.encode()).hexdigest()))

    def paths(self, name):
        return [call for call in self.calls if call[0] == name]

    def fill(self, ref, quantity, price):
        order = self.orders[ref]
        order["filled_quantity"] = str(int(order["filled_quantity"]) + quantity)
        order["filled_price"] = str(price)
        done = int(order["filled_quantity"]) >= int(order["total_quantity"])
        order["status"] = "FILLED" if done else "PARTIAL_FILLED"
        held, last = self.shares.get(order["code"], (0, price))
        self.shares[order["code"]] = (held + (quantity if order["side"] == "BUY" else -quantity), last)

    def _group(self, ref):
        order = {k: v for k, v in self.orders[ref].items() if k != "code"}
        return {"client_order_id": ref, "orders": [order]}

    def __call__(self, path, params, body=None):
        data = json.loads(body) if body else {}
        self.calls.append((path, params, data))
        errors = self.fail.get(path)
        if errors:
            raise errors.pop(0)
        if path == "accounts/list":
            return [{"account_id": KEY, "account_class": "INDIVIDUAL_CASH"}]
        if path == "assets/balances/get":
            return {"account_currency_assets": [dict(currency="USD", cash_balance=self.cash, buying_power=self.cash,
                    option_buying_power=self.cash, net_liquidation_value=self.cash, day_profit_loss="0",
                    unrealized_profit_loss="0")]}
        if path == "assets/positions/list":
            return [dict(symbol=code[:-15] if len(code) > 15 else code, option_symbol=code if len(code) > 15 else None,
                         instrument_type="OPTION" if len(code) > 15 else "EQUITY", currency="USD", quantity=str(held),
                         cost_price=str(price), last_price=str(price), unrealized_profit_loss="0")
                    for code, (held, price) in self.shares.items() if held]
        if path == "orders/historical-orders/list":
            return {"data": [self._group(r) for r, o in self.orders.items() if o["status"] in ("FILLED", "CANCELLED", "FAILED")]}
        if path == "orders/open-orders/list":
            return {"data": [self._group(r) for r, o in self.orders.items()
                             if o["status"] in ("SUBMITTED", "PARTIAL_FILLED")]}
        if path == "orders/get":
            if params["client_order_id"] not in self.orders:
                raise webull.WebullError("invalid", 417)
            return self._group(params["client_order_id"])
        if path == "orders/preview":
            return {"estimated_cost": "1"}
        if path == "orders/place":
            [new] = data["new_orders"]
            option = new["instrument_type"] == "OPTION"
            code = new["symbol"]
            if option:
                leg = new["legs"][0]
                code = venues.option_code(dict(symbol=code, legs=[dict(leg, option_exercise_price=leg["strike_price"])]))
            self.orders[new["client_order_id"]] = dict(
                client_order_id=new["client_order_id"], code=code, symbol=new["symbol"],
                option_symbol=code if option else None, instrument_type=new["instrument_type"], side=new["side"],
                total_quantity=new["quantity"], filled_quantity="0", filled_price=None, filled_time_at=None,
                place_time_at=self.now, limit_price=new["limit_price"], status="SUBMITTED")
            return {"accepted": True}
        assert path == "orders/cancel", path
        if data["client_order_id"] not in self.orders:
            raise webull.WebullError("invalid", 417)
        order = self.orders[data["client_order_id"]]
        if order["status"] in ("SUBMITTED", "PARTIAL_FILLED"):
            order["status"] = "CANCELLED"
        return {"accepted": True}
