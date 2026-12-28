"""An in-memory Webull paper account for venue tests: patch it over ``venues.sandbox``. No network."""

from hashlib import sha256
import json

from backend import venues, webull
from backend.paper import transaction

KEY = "fixture-account"
WORKING = ("PENDING", "SUBMITTED", "PARTIAL_FILLED")
# What POST /trading/orders/replace documents for a simple order. Anything else is a mistake of the caller.
REPLACE_FIELDS = {"client_order_id", "time_in_force", "order_type", "quantity", "limit_price", "stop_price"}
PRICES = {"MARKET": (), "LIMIT": ("limit_price",), "STOP_LOSS": ("stop_price",), "STOP_LOSS_LIMIT": ("limit_price", "stop_price")}


def refusal(message, http_status=417, code="OPENAPI_PARAM_ERR"):
    """The error Webull's documented refusal turns into."""
    return webull.WebullError("invalid", http_status, answer=json.dumps({"error_code": code, "message": message}).encode())


class FakeWebull:
    def __init__(self, cash="25000"):
        self.cash = cash
        self.power = None         # buying power, when open orders reserve part of the cash
        self.shares = {}          # code -> (quantity, last price)
        self.orders = {}          # ref -> order row
        self.calls = []
        self.fail = {}            # path -> WebullError raised (once per entry in the list)
        self.now = None
        self.page_size = None     # orders per page of both order lists; None is one page
        self.before = {}          # path -> function called once, just before that request is handled (a race)
        # What a new size does to an order that has partly filled. Webull does not document it, so a test picks:
        # "refuse" it, or take it as the size that "remaining" units shall have.
        self.resize = "refuse"
        self.after = {}           # path -> WebullError raised once after the request took effect (a lost answer)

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

    def _list(self, statuses, params):
        groups = [self._group(ref) for ref, order in self.orders.items() if order["status"] in statuses]
        if not self.page_size:
            return {"data": groups}
        start = int(params.get("pagination_key", 0))
        end = start + self.page_size
        return {"data": groups[start:end], **({"pagination_key": str(end)} if end < len(groups) else {})}

    def __call__(self, path, params, body=None):
        data = json.loads(body) if body else {}
        self.calls.append((path, params, data))
        errors = self.fail.get(path)
        if errors:
            raise errors.pop(0)
        if race := self.before.pop(path, None):
            race()
        answer = self._answer(path, params, data)
        if lost := self.after.pop(path, None):
            raise lost
        return answer

    def _answer(self, path, params, data):
        if path == "accounts/list":
            return [{"account_id": KEY, "account_class": "INDIVIDUAL_CASH"}]
        if path == "assets/balances/get":
            return {"account_currency_assets": [dict(currency="USD", cash_balance=self.cash, buying_power=self.power or self.cash,
                    option_buying_power=self.power or self.cash, net_liquidation_value=self.cash, day_profit_loss="0",
                    unrealized_profit_loss="0")]}
        if path == "assets/positions/list":
            return [dict(symbol=code[:-15] if len(code) > 15 else code, option_symbol=code if len(code) > 15 else None,
                         instrument_type="OPTION" if len(code) > 15 else "EQUITY", currency="USD", quantity=str(held),
                         cost_price=str(price), last_price=str(price), unrealized_profit_loss="0")
                    for code, (held, price) in self.shares.items() if held]
        if path == "orders/historical-orders/list":
            return self._list(("FILLED", "CANCELLED", "FAILED"), params)
        if path == "orders/open-orders/list":
            return self._list(WORKING, params)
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
                place_time_at=self.now, limit_price=new["limit_price"], status="SUBMITTED",
                order_type=new["order_type"], time_in_force=new["time_in_force"],
                **({"support_trading_session": new["support_trading_session"]} if "support_trading_session" in new else {}))
            return {"accepted": True}
        if path == "orders/replace":
            return self._replace(data)
        assert path == "orders/cancel", path
        if data["client_order_id"] not in self.orders:
            raise webull.WebullError("invalid", 417)
        order = self.orders[data["client_order_id"]]
        if order["status"] in WORKING:
            order["status"] = "CANCELLED"
        return {"accepted": True}

    def _replace(self, data):
        assert set(data) == {"account_id", "modify_orders"} and data["account_id"] == KEY, data
        [new] = data["modify_orders"]
        assert set(new) <= REPLACE_FIELDS, set(new) - REPLACE_FIELDS
        assert all(isinstance(value, str) for value in new.values()), new
        order = self.orders.get(new["client_order_id"])
        if order is None:
            raise refusal("Order not present")
        if order["status"] not in WORKING:
            raise refusal("The order can no longer be modified")
        assert order["instrument_type"] == "EQUITY", "an option order is never replaced"
        kind = new.get("order_type", order["order_type"])
        if any(field not in new for field in PRICES[kind]):
            raise refusal("A price is missing")
        sized, filled = new.get("quantity"), int(order["filled_quantity"] or 0)
        quantity = int(sized or order["total_quantity"])
        if sized and filled:
            if self.resize == "refuse":
                raise refusal("The quantity of a partially filled order cannot be modified")
            quantity += filled if self.resize == "remaining" else 0
        order.update(order_type=kind, total_quantity=str(quantity), time_in_force=new.get("time_in_force", order["time_in_force"]),
                     limit_price=None, stop_price=None)
        order.update({field: new[field] for field in PRICES[kind]})
        return {"client_order_id": new["client_order_id"], "order_id": "ORDER-" + new["client_order_id"]}
