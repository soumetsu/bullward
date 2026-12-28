"""Owner-entered LIVE orders (Prompt 87 E-be): locks, consent, gates, lost answers, fills, switches. Schwab is mocked at the
HTTP boundary, and the locks are opened in single tests only, by patching this process."""
import ast
import asyncio
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import random
import re
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx2 as httpx
import pytest

from backend import auth, live_accounts, live_execution as live, live_order_routes, main, schwab, settings
from backend.brokers import schwab_accounts, schwab_orders, service as broker_service, webull_orders
from backend.brokers.base import Fill, Leg, Order, Position
from backend.brokers.identity import Identities, IdentityError
from backend.observations import initialize_database
from backend.tests import fake_schwab
from backend.tests.fake_schwab import ACCOUNT, CALL, HASH, NUMBER, ORIGIN, TODAY, FakeSchwab, contract, order, stock

BACKEND = Path(live.__file__).parent
LIMITS = dict(max_order_notional="5000", max_market_notional="2000", max_position_pct="40", max_open_orders=10,
              daily_loss_pct="2", options_allowed=True)
BUY = dict(side="buy", instrument="AAPL", quantity=5, order_type="limit", limit_price="190.00")
SELL = dict(side="sell", instrument="AAPL", quantity=5, order_type="limit", limit_price="191.00")
STOP = dict(side="sell", instrument="AAPL", quantity=5, order_type="stop", stop_price="180")


@pytest.fixture
def clock(monkeypatch):
    clock = fake_schwab.Clock()

    class Moment(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now().astimezone(tz)
    monkeypatch.setattr(live, "_now", clock.now)
    monkeypatch.setattr(live, "monotonic", clock.elapsed, raising=False)
    monkeypatch.setattr(live, "FOLLOW_SECONDS", 0)
    monkeypatch.setattr(schwab_accounts, "datetime", Moment)
    monkeypatch.setattr(schwab, "time", SimpleNamespace(time=lambda: clock.now().timestamp(), monotonic=schwab.time.monotonic))
    return clock


@pytest.fixture
def broker(clock, monkeypatch, tmp_path):
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "client-secret-value")
    for name in live.KILL_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    fake = FakeSchwab(clock)
    now = clock.now().timestamp()
    client = schwab.SchwabClient(clock=lambda: now, transport=httpx.MockTransport(fake.read), path=tmp_path / "token.json")
    client.limiter = schwab.RateLimiter(clock=clock.elapsed)
    client._save({"access_token": "ACCESS-TOKEN-1", "refresh_token": "REFRESH-TOKEN-1", "access_expires_at": now + 1700,
                  "refresh_issued_at": now, "refresh_expires_at": now + 6 * 86400})
    schwab.set_client(client)
    ids = Identities(tmp_path / "fingerprint.key")
    broker_service.set_service(broker_service.BrokerService([schwab_accounts.SchwabAccounts(ids)], ids, now=clock.now))
    monkeypatch.setattr(schwab_orders, "ORIGIN", ORIGIN)
    monkeypatch.setattr(schwab_orders, "_transport", httpx.MockTransport(fake.write))
    return fake


class Http:
    """The owner's browser, with the linked account."""

    def __init__(self, db, login):
        owner = auth.create_account(db, auth.SignUp(display_name="Owner", login=login, password="Rudder!Lake7"))["id"]
        self.db, self.owner = db, owner
        self.sign_in()

    def sign_in(self):
        self.client = TestClient(main.app, base_url="http://127.0.0.1:8001", headers={"X-Bullward-Environment": "live"},
                                 cookies={auth.COOKIE_NAME: auth.create_session(self.db, self.owner)[0]})

    def link(self, account_class="taxable"):
        live_accounts.own_login(self.db, self.owner, "schwab")      # this profile signed in: test_live_routes covers how
        found = self.ok("post", "/brokers/schwab/connect")["accounts"]
        chosen = [dict(fingerprint=row["fingerprint"], **({"account_class": account_class} if account_class else {})) for row in found]
        self.account = self.ok("post", "/brokers/schwab/accounts", 201, accounts=chosen)["accounts"][0]["id"]
        self.ok("post", "/brokers/schwab/refresh")
        return self

    def call(self, method, path, **body):
        return self.client.request(method.upper(), "/api/live" + path.replace("{a}", getattr(self, "account", "")),
                                   **({} if method == "get" else {"json": body}))

    def ok(self, method, path, status=200, **body):
        response = self.call(method, path, **body)
        assert response.status_code == status, response.text
        return response.json()

    def refused(self, method, path, status, **body):
        return self.ok(method, path, status, **body)["detail"]

    # ----- the flow of a ticket

    def prepare(self, ticket=BUY, **changes):
        return self.ok("post", "/accounts/{a}/orders/prepare", **{**ticket, **changes})

    def confirm(self, review, status=200, **body):
        return self.ok("post", f"/orders/{review['intent']}/confirm", status,
                       **{"consent": review["consent"], "typed": review["confirm_text"], **body})

    def send(self, ticket=BUY, **changes):
        review = self.prepare(ticket, **changes)
        assert review["can_confirm"], [gate for gate in review["gates"] if not gate["ok"]]
        return self.confirm(review)

    def orders(self):
        return self.ok("get", "/accounts/{a}/orders")

    def state(self, intent):
        self.orders()
        return self.saved(intent)

    def saved(self, intent):
        return rows(self.db, "SELECT state FROM live_order_intents WHERE id=?", intent)[0][0]


def rows(db, sql, *args):
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(sql, args).fetchall()


def failed(review):
    return {gate["code"] for gate in review["gates"] if not gate["ok"]}


def unlock(monkeypatch, *, code=True, setting=True):
    """Locks 1 and 2, in this process and an isolated .env only."""
    monkeypatch.setattr(live, "LIVE_EXECUTION_ACTIVATION_ALLOWED", code)
    settings.ENV_FILE.write_text("BULLWARD_LIVE_EXECUTION=1\n" if setting else "", encoding="utf-8")


@pytest.fixture
def db(temp_db, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    auth._failures.clear()
    monkeypatch.setattr(live, "_ready", set())
    monkeypatch.setattr(live, "_draining", False)
    monkeypatch.setattr(live, "_sending", Counter())
    for memory in ("_sales", "_buys", "_looked", "_order_ids", "_missing_exits"):
        monkeypatch.setattr(live, memory, {})
    monkeypatch.setattr(live, "RECORD_WAITS", (0, 0))
    live.recover(temp_db)
    return temp_db


@pytest.fixture
def linked(db, broker):
    return Http(db, "owner@example.test").link()


def activate(http, rearm=True):
    http.ok("put", "/accounts/{a}/execution/limits", **LIMITS)
    http.ok("post", "/accounts/{a}/execution/activate", typed="activate live trading 4321")
    return http.ok("post", "/accounts/{a}/execution/rearm", typed="re-arm") if rearm else None


@pytest.fixture
def http(linked, monkeypatch):
    """Every lock is open."""
    activate(linked)
    unlock(monkeypatch)
    return linked


# ------------------------------------------------------------------------------- lock 1 and the only door

@pytest.mark.parametrize("name", ["LIVE_EXECUTION_ACTIVATION_ALLOWED", "LIVE_AUTOMATION_ACTIVATION_ALLOWED"])
def test_the_locks_in_the_code_are_false_and_nothing_sets_them(name):
    assert getattr(live, name) is False
    sets = []
    for path, text in product_sources():
        for node in ast.walk(ast.parse(text)):
            stored = isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Store)
            if stored and getattr(node, "id", getattr(node, "attr", None)) == name:
                sets.append(path)
            if isinstance(node, ast.Constant) and node.value == name:
                assert path in ("backend/brokers/schwab_orders.py", "backend/brokers/webull_orders.py"), path     # they read the lock
    assert sets == ["backend/live_execution.py"]
    assert f"\n{name} = False\n" in Path(live.__file__).read_text(encoding="utf-8")


# The three files that may name a write transport, and what the others may use of the gateway.
WRITERS = {"backend/live_execution.py", "backend/brokers/schwab_orders.py", "backend/brokers/webull_orders.py"}
SECRETS = ("schwab_orders", "webull_orders", "SchwabOrders", "WebullOrders", "_TRANSPORTS")
GATEWAY_USE = {"recover", "ticket", "status", "kill", "rearm", "rearm_account", "set_limits", "activate", "deactivate", "orders",
               "prepare", "confirm", "discard", "cancel", "cancel_entries", "cancel_all", "reconcile", "resolve",
               "prepare_liquidation", "confirm_liquidation", "release_accounts"}
GATEWAY_FILES = {"backend/live_order_routes.py": GATEWAY_USE | {"prepare_modify"}, "backend/live_routes.py": GATEWAY_USE,
                 "backend/main.py": GATEWAY_USE | {"resume_claims", "drain"}, "backend/live_verify.py": {"block_write_transports"}}
# The engine of live automation, and nobody else.
RUN_USE = {"SIGNAL_AGE", "UNFINISHED_LOT", "POSITIONS_LAG", "FINAL", "STOCK_COMMISSION", "run_account", "limits_of", "words", "phrase",
           "MISSING_EXIT_REASON", "execution_unlocked", "protection_fill", "automation_days", "watch_daily_loss", "entry_cancel_addressable",
           "untradable", "lot_of", "hand_over_text", "note_run", "disarm", "take_over", "take_lease", "engine_running", "arming_hash",
           "arming_problem", "run_locks", "kill_reason", "kill_mode", "halted_sale_reason", "hand_over_note", "engine_read", "evaluate_only", "holding", "complete", "outside_orders", "not_flat", "lot_left",
           "submit_for_run", "cancel_for_run", "ticket", "et", "UNREAD", "lot_orders", "alive", "covered", "can_still_fill", "read_lately",
           "sale_problem", "shares_of", "unsettled_buys", "never_settled", "unsellable", "taken_away", "left_to_fill"}
# Dynamic imports that exist, word for word. Each takes its name from a table in the same file.
ENGINE = "backend/live_automation.py"
DYNAMIC = {"backend/feed_compare.py": {"import importlib", "importlib.import_module(f'{__package__}.{module_name}')"},
           "backend/live_feed.py": {"import importlib", "importlib.import_module(f'{__package__}.{STREAM_MODULES[venue]}')"},
           "backend/replay_soak.py": {"sys.modules"}}
LOADERS = {"importlib", "runpy", "pkgutil", "imp", "zipimport"}
# Modules that hold the gateway or the engine, and the names they hold them under.
HOLDERS, HELD = {"live_order_routes", "live_automation_routes", "live_automation", "live_routes"}, {"execution", "automation", "live", "*"}


def transport_problems(source, allowed=(), use=GATEWAY_USE):
    """Every way in this source to reach a write transport other than through the public functions of the gateway."""
    tree, found, modules, gateways, holders = ast.parse(source), [], set(), set(), set()
    docs = {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)}
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def report(node):
        if (text := ast.unparse(node)) not in allowed:
            found.append(text)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            origin = getattr(node, "module", None) or ""
            if any(secret in name for secret in SECRETS for name in (origin, *(alias.name for alias in node.names))):
                report(node)
            if {name.split(".")[0] for name in ([origin] if origin else [alias.name for alias in node.names])} & LOADERS:
                report(node)
            if any(alias.name == "*" for alias in node.names) and "brokers" in origin.split("."):
                report(node)
            if origin.split(".")[-1] == "live_execution" or any(alias.name.endswith(".live_execution") for alias in node.names):
                report(node)        # its names one by one, or all of them, or under a dotted path
            if origin.split(".")[-1] in HOLDERS and any(alias.name in HELD for alias in node.names) or any(
                    "." in alias.name and alias.name.split(".")[-1] in HOLDERS for alias in node.names):
                report(node)
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                modules.add(name)
                if alias.name == "live_execution":
                    gateways.add(name)
                if alias.name in HOLDERS:
                    holders.add(name)
    for node in ast.walk(tree):
        text = {ast.Name: "id", ast.Attribute: "attr"}.get(type(node))
        text = getattr(node, text) if text else node.value if isinstance(node, ast.Constant) and id(node) not in docs else None
        if isinstance(text, str) and any(secret in text for secret in SECRETS):
            report(node)
        if isinstance(node, ast.Name):
            parent = parents[id(node)]
            if node.id in gateways and not (isinstance(parent, ast.Attribute) and parent.attr in use):
                report(parent)
            if node.id in ("__import__", "globals", "eval", "exec", "__builtins__", "__loader__", "__spec__"):
                report(parent)
        if isinstance(node, ast.Attribute):
            if node.attr == "__getattribute__":
                report(node)
            if node.attr in HOLDERS or node.attr in HELD and isinstance(node.value, ast.Name) and node.value.id in holders:
                report(node)
            if node.attr in ("modules", "import_module", "_transport") and isinstance(node.value, ast.Name) and node.value.id in modules:
                whole = parents[id(node)]
                report(whole if isinstance(whole, ast.Call) and whole.func is node else node)
            if node.attr == "live_execution" or node.attr == "__dict__" and isinstance(node.value, ast.Name) and node.value.id in modules:
                report(node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("getattr", "vars") and node.args:
            named = len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
            if isinstance(node.args[0], (ast.Name, ast.Attribute)) and ast.unparse(node.args[0]).split(".")[0] in modules and not named:
                report(node)
    return found


def product_sources():
    """(path from the project root, text) of every module that is not a test, wherever the checkout lies."""
    root = BACKEND.parent
    for source in sorted([*BACKEND.rglob("*.py"), *(root / "scripts").rglob("*.py")]):
        path = source.relative_to(root)
        if "tests" not in path.parts:
            yield path.as_posix(), source.read_text(encoding="utf-8")


def test_only_the_gateway_imports_the_write_transports():
    checked = dict(product_sources())
    assert WRITERS <= checked.keys() and len(checked) > 60
    assert {path: found for path, text in checked.items() if path not in WRITERS
            and (found := transport_problems(text, DYNAMIC.get(path, ()), RUN_USE if path == ENGINE else GATEWAY_FILES.get(path, ())))} == {}
    users = {path for path, text in checked.items() for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.Import, ast.ImportFrom))
             and "live_execution" in ast.unparse(node)}
    assert users == {*GATEWAY_FILES, ENGINE}
    engine = {path for path, text in checked.items() for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.Import, ast.ImportFrom))
              and re.search(r"\blive_automation\b", ast.unparse(node))}
    assert engine == {"backend/live_automation_routes.py", "backend/live_order_routes.py", "backend/main.py"}
    routes = {path for path, text in checked.items() for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.Import, ast.ImportFrom))
              and re.search(r"\blive_\w*routes\b", ast.unparse(node))}
    assert routes == {"backend/main.py", "backend/live_order_routes.py", "backend/live_automation_routes.py"}


@pytest.mark.parametrize("code", [
    "from .brokers import schwab_orders", "from backend.brokers.schwab_orders import SchwabOrders as x", "import backend.brokers.webull_orders",
    "from .live_execution import _TRANSPORTS", "from .live_execution import cancel", "from backend.live_execution import *\nschwab_orders",
    "import backend.live_execution", "import backend.live_execution as x",
    "from . import live_execution\nlive_execution._transport(account)", "from . import live_execution as x\nx._schwab_orders",
    "from . import live_execution\ny = live_execution\ny._send", "from . import live_execution\ngetattr(live_execution, name)",
    "from . import live_execution\nsetattr(live_execution, name, True)", "from . import live_execution\nvars(live_execution)",
    "import importlib\nimportlib.import_module('backend.brokers.schwab' + '_orders')", "from importlib import import_module",
    "import importlib\nimportlib.import_module(f'backend.brokers.{b}_orders')", "__import__('backend.brokers.schwab' + '_orders')",
    "from backend import brokers\ngetattr(brokers, 'schwab_' + 'orders')", "from backend import brokers\nbrokers.schwab_orders",
    "import backend\ngetattr(backend.brokers, name)", "from backend import brokers\nbrokers.__dict__[name]",
    "import sys\nsys.modules['backend.brokers.schwab' + '_orders']", "from .brokers import webull_live\nx = 'schwab_orders'",
    "from backend.brokers import *\nglobals()['schwab' + '_orders']", "from .brokers import *", "from . import x\nglobals()[name]",
    "import backend.brokers as b\nb.__getattribute__('schwab_' + 'orders')", "object.__getattribute__(brokers, name)",
    "import backend\nbackend.live_execution", "import runpy", "exec(code)", "eval(code)", "from . import main\nmain.live_execution",
    # Through the routes, which hold the gateway and the engine under other names (Prompt 87 G, M2).
    "from . import live_order_routes\nlive_order_routes.execution.confirm(db)", "from .live_order_routes import execution as x",
    "from . import live_automation_routes as r\nr.automation.live._transport(account)", "from .live_automation_routes import automation",
    "from . import live_routes\nlive_routes.live_execution", "from . import main\nmain.live_order_routes.execution.cancel_all(db)",
    "from . import main\nmain.live_automation.live", "import backend.live_order_routes", "from .live_automation import live",
    "from .live_routes import *"])
def test_the_static_rule_notices_every_way_around(code):
    assert transport_problems(code)


@pytest.mark.parametrize("code", ['"""schwab_orders"""\nfrom . import live_execution as execution\nexecution.confirm(1)',
                                  "from . import schwab\nschwab.get_client()", "rows = p.get('broker_orders')\ngetattr(row, name)"])
def test_the_static_rule_leaves_ordinary_code_alone(code):
    assert transport_problems(code) == []


def test_the_transport_itself_refuses_other_callers_and_a_closed_lock_1(tmp_path, monkeypatch):
    ids = Identities(tmp_path / "other.key")
    with pytest.raises(RuntimeError, match="gateway"):
        schwab_orders.SchwabOrders(ids)
    monkeypatch.setattr(schwab_orders, "_transport", httpx.MockTransport(lambda request: pytest.fail("sent")))
    fingerprint, = ids.remember("schwab", [dict(id=NUMBER, number=NUMBER, hash=HASH)])
    broker_service.set_service(broker_service.BrokerService([], ids))
    writer = live._transport(dict(provider="schwab"))
    for request in (writer.place(fingerprint, {}), writer.preview(fingerprint, {}), writer.cancel(fingerprint, "1")):
        receipt = asyncio.run(request)
        assert receipt.outcome == "unsent" and "locked in the code" in receipt.message


def test_a_webull_account_is_refused_with_every_lock_open(http, broker, monkeypatch):
    """Its transport exists, but the gateway cannot read back, match or cancel Webull orders yet."""
    monkeypatch.setattr(webull_orders, "_transport", httpx.MockTransport(lambda request: pytest.fail("sent")))
    review = http.prepare(BUY)
    with closing(sqlite3.connect(http.db)) as db, db:
        for table in ("live_accounts", "broker_bindings"):
            db.execute(f"UPDATE OR REPLACE {table} SET provider='webull' WHERE provider='schwab'")
    writes = len(broker.writes)
    for answer in (http.call("post", "/accounts/{a}/orders/prepare", **BUY), http.call("post", "/accounts/{a}/execution/activate", typed="x"),
                   http.call("post", f"/orders/{review['intent']}/confirm", consent=review["consent"], typed=review["confirm_text"])):
        assert answer.status_code == 409 and answer.json()["detail"] == webull_orders.UNAVAILABLE
    assert len(broker.writes) == writes


def test_with_lock_1_off_no_combination_reaches_a_transport(linked, broker, monkeypatch):
    """Even with every other lock open and a transport that would accept everything."""
    activate(linked)
    unlock(monkeypatch, code=False)
    broker.rest(order())
    ref = linked.orders()["open"][0]["ref"]
    for ticket in (BUY, SELL, STOP):
        review = linked.prepare(ticket)
        assert review["can_confirm"] and "locked" in review["notice"]
        detail = linked.confirm(review, 423)["detail"]
        assert detail["message"] == "Live execution is locked. No order was sent."
        assert [lock["id"] for lock in detail["locks"]] == ["code"]
        assert linked.saved(review["intent"]) == "prepared"
    linked.refused("post", f"/accounts/{{a}}/orders/{ref}/cancel", 423)
    linked.refused("post", "/accounts/{a}/orders/cancel-entries", 423)
    linked.refused("post", "/accounts/{a}/orders/cancel-all", 423, typed="CANCEL ALL")
    plan = linked.ok("post", "/accounts/{a}/liquidate/prepare")
    linked.refused("post", "/accounts/{a}/liquidate/confirm", 423, batch=plan["batch"], typed=plan["confirm_text"])
    assert linked.ok("post", "/execution/kill")["accounts"][0]["problem"]["locks"][0]["id"] == "code"
    assert broker.writes == []


@pytest.mark.parametrize("off", ["code", "setting", "account", "consent", "kill", "kill setting", "rearm", "recovery"])
def test_each_lock_alone_stops_an_entry(http, broker, monkeypatch, off):
    review = http.prepare()
    status, wanted = 423, {"code": "code", "setting": "setting", "account": "account", "kill": "kill", "rearm": "rearm",
                           "kill setting": "kill", "recovery": "recovery"}.get(off)
    if off in ("code", "setting"):
        unlock(monkeypatch, **{off: False})
    elif off == "account":
        with closing(sqlite3.connect(http.db)) as connection, connection:
            connection.execute("UPDATE live_execution_state SET activated_at=NULL WHERE account IS NOT NULL")
    elif off == "kill":
        with closing(sqlite3.connect(http.db)) as connection, connection:
            connection.execute("UPDATE live_execution_state SET killed=1, killed_at='x' WHERE scope='global'")
    elif off == "kill setting":
        monkeypatch.setenv("SCHWAB_KILL_SWITCH", "1")
    elif off == "rearm":
        with closing(sqlite3.connect(http.db)) as connection, connection:
            connection.execute("UPDATE live_execution_state SET rearm_needed=1 WHERE account IS NOT NULL")
    elif off == "recovery":
        live._ready.clear()
    before = len(broker.writes)         # the preview of an open account
    detail = http.confirm(review, 409 if off == "consent" else status, **({"consent": "0" * 64} if off == "consent" else {}))
    if wanted:
        assert [lock["id"] for lock in detail["detail"]["locks"]] == [wanted]
    assert len(broker.writes) == before and broker.placed() == []


def test_the_setting_comes_from_the_env_file_only_and_is_exactly_1(http, broker, monkeypatch):
    review = http.prepare()
    for text in ("", "BULLWARD_LIVE_EXECUTION=true", "BULLWARD_LIVE_EXECUTION=01", "BULLWARD_LIVE_EXECUTION=11"):
        settings.ENV_FILE.write_text(text, encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setitem(live.os.environ, "BULLWARD_LIVE_EXECUTION", "1")
            assert [lock["id"] for lock in http.confirm(review, 423)["detail"]["locks"]] == ["setting"]
    assert broker.placed() == []


@pytest.mark.parametrize("name", live.KILL_SETTINGS)
@pytest.mark.parametrize("value, on", [("1", True), ("true", True), ("yes!", True), ("0", False), ("off", False), ("", False)])
def test_a_kill_setting_counts_from_either_place(monkeypatch, name, value, on):
    for other in live.KILL_SETTINGS:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, value)
    assert bool(live._killed_by_setting()) is on
    monkeypatch.setenv(name, "0")       # a process value does not hide the file's
    settings.ENV_FILE.write_text(f"{name}={value}\n", encoding="utf-8")
    assert bool(live._killed_by_setting()) is on


def test_nothing_outside_the_live_routes_writes_to_schwab(http, broker, monkeypatch):
    """Paper entry and cancel, automation, Replay, the old flags and stale selections, with every lock open."""
    monkeypatch.setenv("SCHWAB_LIVE_ORDERS", "1")
    paper = TestClient(main.app, base_url="http://127.0.0.1:8001", cookies=http.client.cookies)
    key, before = http.account, (len(broker.writes), len(broker.reads))
    ticket = dict(code="AAPL", option=False, side="BUY", quantity=1, limit="190", request_id="0" * 8 + "-0000-4000-8000-" + "0" * 12)
    answers = [
        paper.post("/api/paper/tickets", json={**ticket, "book": key}),                 # a live id as a paper book
        paper.post("/api/paper/tickets", json={**ticket, "book": "live"}, headers={"X-Bullward-Environment": "live"}),
        paper.post("/api/paper/tickets", json={**ticket, "book": "live"}),
        paper.get(f"/api/paper/automation/active/{key}"), paper.get(f"/api/paper/automation/settings/{key}"),
        paper.post("/api/paper/automation/start", json={"account_id": key}),
        paper.post(f"/api/paper/{key}/ai-close", json={"confirm": True, "orders": []}),
        paper.post("/api/schwab/preview-order", json={"strategy": "single", "symbol": CALL, "quantity": 1, "price": "5"}),
        paper.post("/api/live/accounts/" + key + "/orders/prepare", json=BUY)]          # without the LIVE header
    assert answers[0].status_code == 422 and answers[1].status_code == 409 and answers[-1].status_code == 409
    assert (len(broker.writes), len(broker.reads)) == before
    with pytest.raises(schwab.SchwabError):
        asyncio.run(schwab.get_client().request("POST", ACCOUNT + "/orders", json_body={}))
    assert not hasattr(schwab, "place_order") and len(broker.writes) == before[0]


def test_no_model_is_reachable_from_the_gateway():
    for name in ("live_execution.py", "live_order_routes.py", "brokers/schwab_orders.py", "brokers/webull_orders.py"):
        text = (BACKEND / name).read_text(encoding="utf-8")
        assert not re.search(r"import .*(ai_router|openai|deepseek|gemini|analyzer|chart_agent)", text), name


# ------------------------------------------------------------------------------- access and input

def test_every_order_route_is_served_under_live_and_needs_a_session(db):
    """Over what the app really serves, so a route mounted elsewhere, or without the session, is noticed."""
    ours = {(method.lower(), route.path) for route in live_order_routes.router.routes for method in route.methods}
    served = {(method, path) for path, item in main.app.openapi()["paths"].items() for method in item}
    assert len(ours) == 19 and ours <= served
    assert all(path.startswith("/api/live/") for _, path in ours)
    assert not [path for _, path in served if re.search(r"liquidate|/execution|/orders/prepare", path) and not path.startswith("/api/live/")]
    anonymous = TestClient(main.app, base_url="http://127.0.0.1:8001", headers={"X-Bullward-Environment": "live"})
    for method, path in ours:
        path = path.format(account="lv_" + "a" * 32, intent="a" * 32, ref="a" * 64)
        assert anonymous.request(method, path, json={}).status_code == 401, path


def test_every_order_route_needs_the_owner(http, broker, db):
    review, key = http.prepare(), http.account
    other = Http(db, "other@example.test")
    calls = [("get", "/execution"), ("post", "/execution/kill"), ("post", "/execution/rearm"),
             ("put", "/accounts/{a}/execution/limits"), ("post", "/accounts/{a}/execution/activate"),
             ("post", "/accounts/{a}/execution/deactivate"), ("post", "/accounts/{a}/execution/rearm"), ("get", "/accounts/{a}/orders"),
             ("post", "/accounts/{a}/orders/prepare"), ("post", f"/accounts/{{a}}/orders/{'0' * 64}/cancel"),
             ("post", f"/accounts/{{a}}/orders/{'0' * 64}/modify/prepare"),
             ("post", "/accounts/{a}/orders/cancel-entries"), ("post", "/accounts/{a}/orders/cancel-all"),
             ("get", "/accounts/{a}/reconcile"), ("post", "/accounts/{a}/liquidate/prepare"),
             ("post", "/accounts/{a}/liquidate/confirm"), ("post", f"/orders/{review['intent']}/confirm"),
             ("post", f"/orders/{review['intent']}/discard"), ("post", f"/orders/{review['intent']}/resolve")]
    served = {(method, path.removeprefix("/api/live").replace("{account}", "{a}"))
              for path, item in main.app.openapi()["paths"].items() for method in item
              if re.match(r"/api/live/(execution|orders|accounts/\{account\}/(execution|orders|reconcile|liquidate))", path)}
    assert {(method, path.replace(review["intent"], "{intent}").replace("0" * 64, "{ref}")) for method, path in calls} == served
    anonymous = TestClient(main.app, base_url="http://127.0.0.1:8001", headers={"X-Bullward-Environment": "live"})
    other.account = key
    bodies = {"limits": LIMITS, "prepare": BUY, "confirm": {"consent": review["consent"]}, "resolve": {"resolution": "not_placed"}}
    for method, path in calls:
        body = {} if path.endswith("liquidate/prepare") else bodies.get(path.rsplit("/", 1)[-1], {})
        if path.endswith("/modify/prepare"):
            body = dict(quantity=1, order_type="limit", limit_price="190")
        if "liquidate/confirm" in path:
            body = {"batch": "0" * 32}
        assert anonymous.request(method, "/api/live" + path.replace("{a}", key), json=body).status_code == 401, path
        if "{a}" in path or "/orders/" in path:
            assert other.call(method, path, **body).status_code == 404, path
    assert broker.placed() == [] and http.saved(review["intent"]) == "prepared"


@pytest.mark.parametrize("extra", ["account_hash", "host", "broker_id", "price", "profile"])
def test_a_ticket_with_an_unknown_field_is_refused(http, extra):
    http.refused("post", "/accounts/{a}/orders/prepare", 422, **BUY, **{extra: "x"})


@pytest.mark.parametrize("changes, words", [
    (dict(side="sell_short"), "Short selling"), (dict(side="sell_to_open", instrument=CALL), "Writing options"),
    (dict(side="buy_to_close"), "Short positions"), (dict(legs=[{}, {}]), "Spreads"), (dict(session="am"), "regular hours"),
    (dict(order_type="stop", limit_price=None, stop_price="200"), "Buy orders"), (dict(time_in_force="gtc"), "for the day"),
    (dict(limit_price=None), "Enter a limit"), (dict(order_type="market"), "no limit price"),
    (dict(limit_price="190.001"), "whole cents"), (dict(instrument="BRK.B"), "dot"), (dict(instrument="???"), "ticker")])
def test_anything_outside_the_scope_has_a_plain_refusal(http, broker, changes, words):
    assert words in http.refused("post", "/accounts/{a}/orders/prepare", 422, **{**BUY, **changes})
    assert broker.placed() == []


def test_webull_and_manual_accounts_have_no_orders(db, broker, monkeypatch):
    http = Http(db, "owner@example.test")
    http.account = http.ok("post", "/accounts", 201, name="Fidelity")["id"]
    assert "tracked by hand" in http.refused("post", "/accounts/{a}/orders/prepare", 409, **BUY)
    http.link()
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE broker_bindings SET provider='webull'")
        connection.execute("UPDATE live_accounts SET provider='webull' WHERE kind='broker'")
    unlock(monkeypatch)
    wanted = "Webull live trading is not available for this account."
    for path, body in (("orders/prepare", BUY), ("orders/cancel-entries", {}), ("orders/cancel-all", {}), ("liquidate/prepare", {}),
                       ("execution/activate", {})):
        assert http.refused("post", "/accounts/{a}/" + path, 409, **body) == wanted
    shown = http.ok("get", "/execution")["accounts"]
    assert [(row["orders_available"], row["can_cancel"], row["reason"]) for row in shown] == [(False, False, wanted)]
    assert broker.writes == []


@pytest.mark.parametrize("account_class, kind, words", [
    ("retirement", "MARGIN", "Retirement"), (None, "MARGIN", "Retirement"),         # Schwab calls an IRA cash or margin too
    ("taxable", "MYSTERY", "cash or margin")])
def test_only_an_account_the_owner_called_taxable_can_be_activated_or_buy(db, broker, monkeypatch, account_class, kind, words):
    broker.kind = kind
    http = Http(db, "owner@example.test").link(account_class)
    unlock(monkeypatch)
    http.ok("put", "/accounts/{a}/execution/limits", **LIMITS)
    row, = http.ok("get", "/execution")["accounts"]
    assert not row["orders_available"] and not row["active"] and words in row["reason"]
    assert words in http.refused("post", "/accounts/{a}/execution/activate", 409, typed=row["activation_text"])
    review = http.prepare()
    assert "account_type" in failed(review) and not review["can_confirm"]
    review = http.prepare(SELL)                             # nor does it sell from here
    assert [lock["id"] for lock in http.confirm(review, 423)["detail"]["locks"]] == ["account"]
    broker.rest(order())
    for path, body in (("cancel-entries", {}), ("cancel-all", {"typed": "CANCEL ALL"})):
        assert "read-only here" in http.refused("post", "/accounts/{a}/orders/" + path, 409, **body)
    assert broker.writes == []


def test_calling_an_active_account_retirement_ends_its_activation(http, broker):
    assert http.send()["state"] == "accepted"
    review = http.prepare()
    for account_class in ("retirement", "taxable"):         # and taxable again does not bring it back
        http.ok("put", "/accounts/{a}/class", account_class=account_class)
        http.ok("post", "/brokers/schwab/refresh")
        if account_class == "taxable":
            review = http.prepare()
        assert "account" in [lock["id"] for lock in http.confirm(review, 423)["detail"]["locks"]]
        assert not http.ok("get", "/execution")["accounts"][0]["active"]
        if account_class == "retirement":                   # what was sent before can still be cancelled
            assert http.ok("post", "/accounts/{a}/orders/cancel-entries")["cancelled"][0]["ended"]
    assert len(broker.placed()) == 1
    activate(http)
    assert http.send()["state"] == "accepted"


# ------------------------------------------------------------------------------- life of an intent

def test_an_order_goes_out_once_as_reviewed(http, broker):
    review = http.prepare()
    assert review["description"] == "BUY 5 AAPL" and review["confirm_text"] is None and review["notice"] is None
    assert review["estimate"] == dict(price="190", value="950.00", fees="0.00", total="950.00",
                                      note="Exchange and regulatory fees are not included.")
    sent = http.confirm(review)
    assert sent["state"] == "accepted" and [event["to_state"] for event in sent["events"]] == ["prepared", "dispatching", "accepted"]
    assert broker.placed() == [{
        "orderType": "LIMIT", "session": "NORMAL", "duration": "DAY", "orderStrategyType": "SINGLE",
        "complexOrderStrategyType": "NONE", "price": "190.00", "orderLegCollection": [
            {"instruction": "BUY", "quantity": 5, "instrument": {"symbol": "AAPL", "assetType": "EQUITY"}}]}]
    again = http.confirm(review)
    assert again["state"] == "accepted" and len(broker.placed()) == 1       # the saved status, not a second order
    assert http.state(review["intent"]) == "working"
    assert "corr-1" in sent["events"][-1]["reason"]


def test_dispatching_is_written_before_the_request_leaves(http, broker):
    seen = []

    def place(body):
        seen.append(rows(http.db, "SELECT state FROM live_order_intents WHERE state NOT IN ('void')"))
        return broker.accept(body)
    broker.place = place
    http.send()
    assert seen == [[("dispatching",)]]


def test_a_second_order_waits_for_the_answer_of_the_first(http, broker):
    answers = []

    def place(body):
        review = second.prepare(SELL)
        answers.append(second.confirm(review, 409)["detail"])
        return broker.accept(body)
    second = Http.__new__(Http)
    second.__dict__.update(http.__dict__)
    broker.place = place
    http.send()
    assert "being sent" in answers[0] and len(broker.placed()) == 1


def test_an_order_that_ended_after_the_read_is_not_overlooked(http, broker, clock, monkeypatch):
    """Another tab sells the holding, filled at once, between this order's fresh read and its claim."""
    read = live._facts
    review = http.prepare(SELL, quantity=100)

    async def facts(account, order=None):
        found = await read(account, order)
        if order is not None and not broker.placed():
            monkeypatch.setattr(live, "_facts", read)
            clock.advance(1)
            row = live._load(http.db, http.owner, http.account)
            session = rows(http.db, "SELECT session FROM live_order_intents")[0][0]
            fields = live.ticket("sell", "AAPL", 100, "market", None, None, "day", "normal", None)
            with live.transaction(http.db) as db:
                sold = live._save_intent(db, http.owner, session, row, fields, live._Review(), "SELL 100 AAPL", clock.now())
            broker.place = broker.filled
            await live.confirm(http.db, http.owner, session, sold["id"], sold["payload_hash"], "SELL 100 AAPL")
            clock.advance(1)
            await live.orders(http.db, http.owner, http.account)
            assert http.saved(sold["id"]) == "filled"
        return found
    monkeypatch.setattr(live, "_facts", facts)
    assert "just ended" in http.confirm(review, 409)["detail"]
    assert len(broker.placed()) == 1


def test_consent_expires_after_60_seconds(http, broker, clock):
    review = http.prepare()
    clock.advance(live.CONSENT_SECONDS + 1)
    assert "expired" in http.confirm(review, 409)["detail"]
    assert http.saved(review["intent"]) == "void" and broker.placed() == []


def test_a_changed_ticket_voids_the_earlier_consent(http, broker):
    first, second = http.prepare(), http.prepare(quantity=4)
    assert http.saved(first["intent"]) == "void" and first["consent"] != second["consent"]
    assert http.confirm(first)["state"] == "void"
    http.confirm(second, 409, consent=first["consent"])
    assert broker.placed() == []
    http.prepare(quantity=1_000_000)                        # also when the changed ticket passes no gate
    assert http.saved(second["intent"]) == "void"
    third = http.prepare()
    assert http.ok("post", f"/orders/{third['intent']}/discard")["state"] == "void"


def test_consent_belongs_to_the_session_that_prepared_it(http, broker):
    review = http.prepare()
    http.sign_in()
    assert "another session" in http.confirm(review, 409)["detail"] and broker.placed() == []


def test_a_new_login_of_the_broker_voids_activation_and_consent(http, broker):
    review = http.prepare()
    http.ok("post", "/brokers/schwab/disconnect")
    assert "not connected" in http.confirm(review, 409)["detail"]
    http.link()
    assert [lock["id"] for lock in http.confirm(review, 423)["detail"]["locks"]] == ["account"]
    assert broker.placed() == []


@pytest.mark.parametrize("ticket, text", [
    (dict(quantity=5), None), (dict(quantity=6), "BUY 6 AAPL"),
    (dict(instrument=CALL, quantity=2, limit_price="5.10"), f"BUY 2 {CALL}"), (dict(instrument=CALL, quantity=1, limit_price="5"), None)])
def test_a_large_order_is_typed(http, broker, ticket, text):
    review = http.prepare(**ticket)
    assert review["confirm_text"] == text
    if text:
        assert text in http.confirm(review, 422, typed="yes")["detail"] and broker.placed() == []
        assert http.confirm(review, typed=f" {text.lower()} ")["state"] == "accepted"


def test_five_percent_of_equity_is_typed_too(http, broker):
    broker.current["liquidationValue"] = broker.initial["liquidationValue"] = 18000.0
    broker.positions = []
    assert http.prepare()["confirm_text"] == "BUY 5 AAPL"       # $950 of $18,000


def test_every_check_runs_again_when_the_owner_confirms(http, broker):
    review = http.prepare()
    broker.current["buyingPower"] = 100.0
    detail = http.confirm(review, 409)["detail"]
    assert "Buying power" in detail["message"] and http.saved(review["intent"]) == "prepared" and broker.placed() == []


def test_a_market_order_that_became_dearer_needs_a_new_review(http, broker):
    review = http.prepare(order_type="market", limit_price=None)
    broker.quotes["AAPL"] = dict(bidPrice=195.0, askPrice=195.02)
    assert "value changed" in http.confirm(review, 409)["detail"] and http.saved(review["intent"]) == "void"
    assert broker.placed() == []


def test_a_restart_makes_a_running_order_unknown_and_blocks_entries(http, broker, monkeypatch):
    sent, waiting = http.send(), http.prepare()
    with closing(sqlite3.connect(http.db)) as connection, connection:
        connection.execute("DROP TRIGGER live_intent_sent_once")
        connection.execute("DROP TRIGGER live_intent_bound_once")
        connection.execute("UPDATE live_order_intents SET state='dispatching', broker_ref=NULL WHERE id=?", (sent["id"],))
    live.recover(http.db)
    assert (http.saved(sent["id"]), http.saved(waiting["intent"])) == ("unknown", "void")
    broker.orders.clear()                                   # else the next read finds it
    review = http.prepare(SELL)
    assert review["can_confirm"] and http.confirm(review)["state"] == "accepted"        # an exit does not wait
    broker.orders.clear()
    review = http.prepare()
    assert failed(review) == {"unknown_orders"} and {lock["id"] for lock in review["locks"]} == {"rearm"}
    http.ok("post", "/accounts/{a}/execution/rearm", typed="re-arm")
    assert http.prepare()["locks"] == [] and failed(http.prepare()) == {"unknown_orders"}


def test_an_answer_that_could_not_be_recorded_becomes_unknown(http, broker, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(live, "_move", lambda db, row, state, *args, original=live._move, **values: original(
            db, row, state, *args, **values) if state != "accepted" else (_ for _ in ()).throw(sqlite3.OperationalError("full")))
        assert http.send()["state"] == "dispatching"        # not lost, and not called sent either
    broker.orders.clear()
    assert rows(http.db, "SELECT state FROM live_order_intents WHERE state<>'void'") == [("dispatching",)]
    http.orders()
    assert rows(http.db, "SELECT state FROM live_order_intents WHERE state<>'void'") == [("unknown",)]


# ------------------------------------------------------------------------------- entry gates

@pytest.mark.parametrize("change, codes", [
    (lambda b: b.broken.add(ACCOUNT), {"fresh_account", "fresh_balances", "account_type"}),
    (lambda b: b.broken.add(ACCOUNT + "/orders"), {"fresh_account", "exposure_known"}),
    (lambda b: b.broken.add("/marketdata/v1/quotes"), {"quote"}),
    (lambda b: b.quotes["AAPL"].update(bidPrice=189.0), {"quote"}),                         # spread
    (lambda b: b.quotes["AAPL"].update(quoteTime=b.clock.ms(30)), {"quote"}),               # stale
    (lambda b: b.quotes["AAPL"].update(askSize=0), {"quote"}),
    (lambda b: b.initial.clear(), {"daily_loss"}),                                          # today's result is unknown
    (lambda b: b.initial.update(liquidationValue=102100.0), {"daily_loss"}),                # -2.06%
    (lambda b: b.positions[0].update(currentDayProfitLoss=-2500.0), {"daily_loss"}),        # a deposit would hide it
    (lambda b: b.current.pop("buyingPower"), {"buying_power"}),
    (lambda b: b.current.update(buyingPower=900.0), {"buying_power"}),
    (lambda b: b.current.pop("liquidationValue"), {"fresh_balances"}),
    (lambda b: b.extra.update(isClosingOnlyRestricted=True), {"restrictions"}),
    (lambda b: b.current.update(maintenanceCall=-50.0), {"restrictions"}),
    (lambda b: b.positions[0].pop("marketValue"), {"exposure_known"}),
    (lambda b: b.positions[0].update(marketValue=39500.0), {"position_size"}),
    (lambda b: b.positions.append(stock("MSFT", 10, 80500.0)), {"portfolio_exposure"}),
    (lambda b: b.rest(order("BUY", "AAPL", 110, price="190.00")), {"position_size"}),       # an open buy counts
    (lambda b: b.rest(order("BUY", "MSFT", 1, "MARKET", None)), {"exposure_known"}),
    (lambda b: [b.rest(order("SELL", "AAPL", 1, price="250.00")) for _ in range(10)], {"open_orders"}),
    (lambda b: setattr(b, "kind", "CASH"), {"settled_cash"}),                               # Schwab states none
    (lambda b: setattr(b, "kind", "MYSTERY"), {"account_type", "settled_cash"}),
    (lambda b: setattr(b, "positions", None), {"fresh_account", "exposure_known"}),
])
def test_each_entry_gate_fails_closed(http, broker, change, codes):
    assert http.prepare()["can_confirm"]
    change(broker)
    review = http.prepare()
    assert failed(review) == codes and not review["can_confirm"] and review["intent"] is None
    assert broker.placed() == []


@pytest.mark.parametrize("ticket, codes", [
    (dict(quantity=27), {"order_size"}), (dict(quantity=11, order_type="market", limit_price=None), {"market_size"}),
    (dict(limit_price="250"), {"price"}), (dict(instrument="MSFT"), {"quote"})])
def test_order_limits(http, ticket, codes):
    assert failed(http.prepare(**ticket)) == codes


def test_entries_need_limits_and_options_need_the_owner(linked, broker):
    assert "limits" in failed(linked.prepare())
    linked.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "options_allowed": False})
    assert failed(linked.prepare(instrument=CALL, quantity=1, limit_price="5")) == {"options"}


@pytest.mark.parametrize("bid, ask, ok", [
    (12.00, 12.01, True), (12.00, 12.03, True), (12.00, 12.04, False),      # 8, 25 and 33 basis points
    (3.99, 4.00, False), (600.00, 601.40, True), (600.00, 601.60, False)])  # a cent is wide for a $4 stock
def test_a_stock_entry_uses_the_swing_spread_cap(http, broker, bid, ask, ok):
    """25 basis points of the price, not the 5 of a scalp. An exit is never held up by a spread."""
    broker.quotes["AAPL"] = dict(bidPrice=bid, askPrice=ask)
    review = http.prepare(quantity=1, limit_price=str(ask))
    assert failed(review) == (set() if ok else {"quote"})
    assert ok or "Spread" in next(gate["message"] for gate in review["gates"] if gate["code"] == "quote")
    assert http.prepare(SELL, quantity=1, limit_price=str(bid))["can_confirm"]


@pytest.mark.parametrize("name, bid, ask, ok", [
    (CALL, 5.00, 5.50, True), (CALL, 5.00, 5.60, False), (CALL, 1.00, 1.12, False),     # $0.50 and 10%
    (TODAY, 1.00, 1.05, True), (TODAY, 1.00, 1.08, False), (TODAY, 5.00, 5.15, False)])   # expiring today: $0.10 and 5%
def test_an_option_entry_uses_the_swing_limits_unless_it_expires_today(http, broker, name, bid, ask, ok):
    broker.quotes[name].update(bidPrice=bid, askPrice=ask)
    assert failed(http.prepare(instrument=name, quantity=1, limit_price=str(ask))) == (set() if ok else {"quote"})


@pytest.mark.parametrize("change", [dict(openInterest=100), dict(totalVolume=5), dict(bidPrice=3.0)])
def test_option_liquidity_and_the_underlying_quote_are_checked(http, broker, change):
    ticket = dict(instrument=CALL, quantity=1, limit_price="5")
    assert http.prepare(**ticket)["can_confirm"]
    broker.quotes[CALL].update(change)
    assert failed(http.prepare(**ticket)) == {"quote"}
    broker.quotes[CALL] = dict(bidPrice=5.0, askPrice=5.1, openInterest=5000)
    broker.quotes["SPY"]["quoteTime"] = broker.clock.ms(60)
    assert failed(http.prepare(**ticket)) == {"quote"}


def test_an_option_order_is_priced_per_contract(http, broker):
    review = http.prepare(instrument=CALL, quantity=1, limit_price="5.1")
    assert review["estimate"]["total"] == "510.65" and review["estimate"]["fees"] == "0.65"
    http.confirm(review)
    assert broker.placed()[0]["orderLegCollection"] == [
        {"instruction": "BUY_TO_OPEN", "quantity": 1, "instrument": {"symbol": "SPY   270115C00600000", "assetType": "OPTION"}}]


def test_an_account_whose_position_list_schwab_left_out_fails_closed(http, broker):
    """D-be N8: a left-out list is unknown, not empty, until Gate D-RO shows the real shape of an empty account."""
    broker.positions, broker.current["cashBalance"] = None, 100000.0
    review = http.prepare()
    assert not review["can_confirm"] and {"fresh_account", "exposure_known"} <= failed(review)


def test_an_earlier_order_that_schwab_does_not_list_yet_counts(http, broker):
    http.send(quantity=25)          # $4,750
    broker.orders.clear()
    broker.current["buyingPower"] = 5000.0
    assert failed(http.prepare()) == {"buying_power"}


CLOSED = [datetime(2026, 12, 23, 21, 30, tzinfo=UTC), datetime(2026, 12, 23, 14, 0, tzinfo=UTC),
          datetime(2026, 12, 25, 16, 0, tzinfo=UTC), datetime(2026, 12, 24, 18, 5, tzinfo=UTC)]


@pytest.mark.parametrize("moment", CLOSED)
def test_market_orders_need_regular_hours(http, clock, moment):
    """After the close, before the open, on a holiday and after an early close."""
    clock.set(moment)
    assert "market_hours" in failed(http.prepare(order_type="market", limit_price=None))
    assert failed(http.prepare(dict(SELL, order_type="market", limit_price=None))) == {"market_hours"}
    assert http.prepare(SELL)["can_confirm"] and http.prepare(STOP)["can_confirm"]
    assert "regular hours only" in http.refused("post", "/accounts/{a}/liquidate/prepare", 409)


@pytest.mark.parametrize("day, name, cutoff", [(23, TODAY, "15:30"), (24, "SPY261224C00600000", "12:30")])
def test_same_day_contracts_warn_and_remain_available_until_the_close(http, broker, clock, day, name, cutoff):
    """30 minutes before the close: 15:30 ET, and 12:30 ET on an early-close day."""
    broker.quotes[name] = dict(broker.quotes[TODAY])
    hour = datetime(2026, 12, day, int(cutoff[:2]) + 5, 30, tzinfo=UTC)
    ticket = dict(instrument=name, quantity=1, limit_price="1.02")
    clock.set(hour - timedelta(minutes=2))
    review = http.prepare(**ticket)
    assert review["can_confirm"], review["gates"]
    assert any("expires at End of Day" in warning and f"{cutoff} ET" in warning for warning in review["warnings"])
    assert live.close_before(hour.date()).strftime("%H:%M") == cutoff
    clock.set(hour + timedelta(seconds=1))
    assert http.prepare(**ticket)["can_confirm"]
    broker.positions = [contract(name, 1, 100.0)]
    assert http.prepare(side="sell", instrument=name, quantity=1, limit_price="1.00")["can_confirm"]
    due = http.orders()["expiring_today"]
    assert [row["instrument"] for row in due] == [name] and cutoff in due[0]["close_before"]


# ------------------------------------------------------------------------------- exits

def test_exits_pass_with_the_kill_switch_a_loss_and_restrictions(http, broker):
    broker.initial["liquidationValue"] = 200000.0
    broker.extra["isClosingOnlyRestricted"], broker.current["buyingPower"] = True, 0.0
    http.ok("post", "/execution/kill")
    assert {lock["id"] for lock in http.prepare()["locks"]} == {"kill", "rearm"}
    for ticket in (SELL, STOP, dict(SELL, order_type="market", limit_price=None),
                   dict(STOP, order_type="stop_limit", limit_price="179")):
        assert http.send(ticket)["state"] == "accepted"
    assert [body["orderLegCollection"][0]["instruction"] for body in broker.placed()] == ["SELL"] * 4
    assert (broker.placed()[-1]["stopPrice"], broker.placed()[-1]["price"]) == ("180.00", "179.00")


def test_an_exit_sells_at_most_what_is_held_and_free(http, broker):
    sell = lambda quantity: failed(http.prepare(SELL, quantity=quantity))
    assert sell(100) == set() and sell(101) == {"held"}
    broker.rest(order("SELL", quantity=60, price="250.00"))
    assert sell(40) == set() and sell(41) == {"held"}
    http.send(SELL, quantity=30)
    broker.orders.pop()                             # sent, but not listed yet
    assert sell(10) == set() and sell(11) == {"held"}
    broker.positions[0]["longQuantity"] = 95.75
    assert sell(5) == set() and sell(6) == {"held"}
    assert "holds no MSFT" in str(http.prepare(SELL, instrument="MSFT")["gates"])
    broker.broken.add(ACCOUNT)
    assert "fresh_account" in failed(http.prepare(SELL, quantity=1))


def test_an_option_exit_closes_the_contract(http, broker):
    broker.positions = [contract()]
    http.send(side="sell", instrument=CALL, quantity=2, limit_price="5.05")
    assert broker.placed()[0]["orderLegCollection"][0]["instruction"] == "SELL_TO_CLOSE"


@pytest.mark.parametrize("ticket", [dict(STOP, stop_price="190"), dict(STOP, stop_price="300"), dict(SELL, limit_price="19")])
def test_an_exit_price_has_to_make_sense(http, ticket):
    assert failed(http.prepare(ticket)) == {"price"}


def test_an_exit_without_a_quote_is_typed_and_warned_but_possible(http, broker):
    broker.broken.add("/marketdata/v1/quotes")
    review = http.prepare(dict(SELL, order_type="market", limit_price=None))
    assert review["confirm_text"] == "SELL 5 AAPL" and "No current bid" in str(review["warnings"])
    assert http.confirm(review)["state"] == "accepted"


def test_an_exit_does_not_wait_for_the_readers_back_off(http, broker):
    """After a failed read the shared reader leaves Schwab alone for a while. Only a rate limit holds an exit back."""
    broker.broken.add(ACCOUNT)
    assert not http.prepare(SELL)["can_confirm"]
    broker.broken.clear()
    assert http.send(SELL)["state"] == "accepted"


# ------------------------------------------------------------------------------- lost answers

LOST = {"read timeout": lambda: httpx.ReadTimeout("x"), "500": lambda: httpx.Response(500), "503": lambda: httpx.Response(503),
        "no location": lambda: httpx.Response(201), "redirect": lambda: httpx.Response(302, headers={"Location": ORIGIN}),
        "other account": lambda: httpx.Response(201, headers={"Location": f"{ORIGIN}/trader/v1/accounts/OTHER/orders/1"}),
        "write error": lambda: httpx.WriteError("x")}


def lose(broker, answer="read timeout", copies=1, **changes):
    def place(body):
        for _ in range(copies):
            broker.rest({**body, **changes})
        return LOST[answer]()
    broker.place = place


@pytest.mark.parametrize("answer", LOST)
def test_a_lost_answer_is_unknown_and_never_sent_again(http, broker, answer):
    lose(broker, answer, copies=0)
    review = http.prepare()
    assert http.confirm(review)["state"] == "unknown"
    assert http.confirm(review)["state"] == "unknown" and len(broker.placed()) == 1
    http.orders()
    assert http.saved(review["intent"]) == "unknown" and failed(http.prepare()) == {"unknown_orders"}
    assert http.prepare(SELL)["can_confirm"] and len(broker.placed()) == 1


@pytest.mark.parametrize("answer", [httpx.ConnectError("x"), httpx.ConnectTimeout("x"), httpx.Response(400, json={
    "message": f"No. Account {NUMBER}"}), httpx.Response(401), httpx.Response(403), httpx.Response(429)])
def test_a_request_that_schwab_did_not_take_is_rejected_and_released(http, broker, answer):
    broker.place = lambda body: answer
    review = http.prepare()
    sent = http.confirm(review)
    assert sent["state"] == "rejected" and NUMBER not in str(sent)
    assert rows(http.db, "SELECT released_at IS NOT NULL FROM live_order_intents WHERE id=?", sent["id"]) == [(1,)]
    assert http.confirm(review)["state"] == "rejected" and len(broker.placed()) == 1
    broker.place = broker.accept
    assert http.prepare()["can_confirm"]


def test_one_match_settles_a_lost_order(http, broker):
    broker.rest(order("BUY", quantity=5, price="190.00"))       # the same order from an hour ago
    broker.orders[0]["enteredTime"] = "2026-12-23T14:00:00+0000"
    lose(broker)
    sent = http.send()
    assert sent["state"] == "unknown" and http.state(sent["id"]) == "working"
    view = http.ok("get", "/accounts/{a}/reconcile")
    assert view["unknown"] == [] and len(broker.placed()) == 1
    assert [row["intent"] for row in view["open"] if row["intent"]] == [sent["id"]]


@pytest.mark.parametrize("changes", [
    dict(price="190.01"), dict(duration="GOOD_TILL_CANCEL"), dict(orderType="MARKET"), dict(quantity=6, remainingQuantity=6),
    dict(enteredTime="2026-12-23T14:57:00+0000"), dict(enteredTime="2026-12-23T15:05:00+0000"), dict(enteredTime=None)])
def test_an_order_that_differs_is_no_match(http, broker, changes):
    lose(broker, **changes)
    sent = http.send()
    assert http.state(sent["id"]) == "unknown"
    assert http.ok("get", "/accounts/{a}/reconcile")["unknown"][0]["candidates"] == []


def test_several_matches_wait_for_the_owner(http, broker):
    lose(broker, copies=2)
    sent = http.send()
    view = http.ok("get", "/accounts/{a}/reconcile")
    lost = view["unknown"][0]
    assert lost["id"] == sent["id"] and len(lost["candidates"]) == 2 and lost["confirm_text"] == "RESOLVE BUY 5 AAPL"
    path = f"/orders/{sent['id']}/resolve"
    assert "Choose it instead" in http.refused("post", path, 409, resolution="not_placed", typed=lost["confirm_text"])
    http.refused("post", path, 422, resolution="matched", ref=lost["candidates"][0]["ref"], typed="yes")
    http.refused("post", path, 409, resolution="matched", ref="0" * 64, typed=lost["confirm_text"])
    settled = http.ok("post", path, resolution="matched", ref=lost["candidates"][0]["ref"], typed=lost["confirm_text"])
    assert settled["state"] == "working" and settled["broker_ref"] == lost["candidates"][0]["ref"]
    http.refused("post", path, 409, resolution="not_placed", typed=lost["confirm_text"])
    assert len(broker.placed()) == 1


def test_a_bound_order_is_no_candidate(http, broker):
    first = http.send()
    lose(broker, copies=0)
    second = http.send()
    assert http.state(second["id"]) == "unknown" and http.saved(first["id"]) == "working"


def test_the_owner_can_state_that_an_order_was_never_placed(http, broker, clock):
    lose(broker, copies=0)
    sent = http.send()
    body = dict(resolution="not_placed", typed="resolve buy 5 aapl")
    assert "Wait" in http.refused("post", f"/orders/{sent['id']}/resolve", 409, **body)
    clock.advance(121)
    broker.broken.add(ACCOUNT + "/orders")
    http.refused("post", f"/orders/{sent['id']}/resolve", 503, **body)
    broker.broken.clear()
    assert http.ok("post", f"/orders/{sent['id']}/resolve", **body)["state"] == "rejected"
    broker.place = broker.accept
    assert http.prepare()["can_confirm"]


# ------------------------------------------------------------------------------- fills

def report(http, broker, **changes):
    sent = http.send()
    broker.orders[-1].update(changes)
    http.orders()
    return rows(http.db, "SELECT state, filled_quantity, average_price, released_at IS NOT NULL FROM live_order_intents WHERE id=?",
                sent["id"])[0]


@pytest.mark.parametrize("changes, wanted", [
    (FakeSchwab.fill(5), ("filled", "5", "190.02", 1)),
    ({**FakeSchwab.fill(2), "status": "WORKING", "remainingQuantity": 3}, ("partial", "2", "190.02", 0)),
    ({**FakeSchwab.fill(2), "status": "CANCELED"}, ("cancelled", "2", "190.02", 1)),
    ({**FakeSchwab.fill(2), "status": "REPLACED"}, ("cancelled", "2", "190.02", 1)),
    (dict(status="CANCELED", remainingQuantity=0), ("cancelled", "0", None, 1)),
    (dict(status="REJECTED", remainingQuantity=0), ("rejected", "0", None, 1)),
    (dict(status="EXPIRED", remainingQuantity=0), ("expired", "0", None, 1)),
    (dict(status="PENDING_ACTIVATION"), ("working", "0", None, 0)),
    (dict(status="AWAITING_MANUAL_REVIEW"), ("working", "0", None, 0)),
    (dict(status="UNKNOWN"), ("working", "0", None, 0)),
    ({**FakeSchwab.fill(2), "filledQuantity": 5}, ("unknown", None, None, 0)),              # the legs prove 2
    (dict(status="CANCELED", filledQuantity=None, remainingQuantity=None), ("unknown", None, None, 0)),
])
def test_fills_come_from_the_broker(http, broker, changes, wanted):
    assert report(http, broker, **changes) == wanted


def test_an_unclear_final_report_blocks_entries_until_it_is_settled(http, broker):
    report(http, broker, status="CANCELED", filledQuantity=None, remainingQuantity=None)
    assert failed(http.prepare()) == {"unknown_orders"}
    lost = http.ok("get", "/accounts/{a}/reconcile")["unknown"][0]
    assert lost["resolutions"] == ["settled"]
    path = f"/orders/{lost['id']}/resolve"
    http.refused("post", path, 409, resolution="not_placed", typed=lost["confirm_text"])
    http.refused("post", path, 422, resolution="settled", filled_quantity="6", typed=lost["confirm_text"])
    assert http.ok("post", path, resolution="settled", filled_quantity="3", typed=lost["confirm_text"])["state"] == "cancelled"
    assert http.prepare()["can_confirm"]


# ------------------------------------------------------------------------------- cancel, kill and liquidate

def resting(broker):
    """Outside orders of every kind, by name."""
    broker.positions = [stock(), contract()]
    return {broker.rest(body): name for name, body in {
        "buy": order(), "buy option": order("BUY_TO_OPEN", CALL, 1, price="1.00"), "stop": order("SELL", kind="STOP", price=None, stop="150"),
        "target": order("SELL", price="250.00"), "short": order("SELL", "MSFT", price="900.00"),
        "write": order("SELL_TO_OPEN", CALL, 1, price="9.00"), "close": order("SELL_TO_CLOSE", CALL, 1, price="9.00")}.items()}


def deleted(broker, names=None):
    found = [re.search(r"(\d+)$", path)[1] for method, path, _ in broker.writes if method == "DELETE"]
    return {names[order_id] for order_id in found} if names else found


def test_cancel_entries_leaves_every_exit(http, broker):
    names = resting(broker)
    view = {row["ref"]: row for row in http.orders()["open"]}
    assert sorted((row["role"], row["protective"]) for row in view.values()) == [
        ("entry", False)] * 4 + [("exit", False)] * 2 + [("exit", True)]
    done = http.ok("post", "/accounts/{a}/orders/cancel-entries")
    assert deleted(broker, names) == {"buy", "buy option", "short", "write"}
    assert all(row["ended"] and row["broker_status"] == "CANCELED" for row in done["cancelled"]) and len(done["open"]) == 3
    assert [row for row in done["positions"] if row["instrument"] == "AAPL"] == [
        dict(instrument="AAPL", quantity="100", protected="5", free_to_sell="90")]


def test_cancel_all_warns_about_protection_first(http, broker):
    names = resting(broker)
    detail = http.refused("post", "/accounts/{a}/orders/cancel-all", 409)
    assert detail["confirm_text"] == "CANCEL ALL" and len(detail["protective"]) == 1 and deleted(broker) == []
    http.ok("post", "/accounts/{a}/orders/cancel-all", typed="cancel all")
    assert deleted(broker, names) == set(names.values())


def test_a_cancel_is_only_what_the_broker_reports_afterwards(http, broker):
    sent = http.send()
    ref = http.orders()["open"][0]["ref"]

    def race(order_id):         # it filled while the request was on its way
        broker.order(order_id).update(FakeSchwab.fill(5))
        return httpx.Response(200)
    broker.cancel = race
    done = http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")["cancelled"][0]
    assert (done["broker_status"], done["filled"], done["ended"]) == ("FILLED", "5", True)
    assert http.saved(sent["id"]) == "filled"
    http.refused("post", f"/accounts/{{a}}/orders/{ref}/cancel", 404)
    ref = [row["ref"] for row in (http.send(), http.orders())[1]["open"]][0]
    broker.cancel = lambda order_id: httpx.ReadTimeout("x")
    done = http.ok("post", f"/accounts/{{a}}/orders/{ref}/cancel")["cancelled"][0]
    assert (done["request"], done["ended"]) == ("unknown", False) and len(deleted(broker)) == 2     # asked once


def test_the_kill_switch_stops_entries_and_keeps_protection(http, broker):
    names, waiting = resting(broker), http.prepare()
    done = http.ok("post", "/execution/kill", reason="stop")
    assert deleted(broker, names) == {"buy", "buy option", "short", "write"}
    assert http.saved(waiting["intent"]) == "void" and done["status"]["kill"]["on"]
    assert len(done["accounts"][0]["open"]) == 3
    assert {lock["id"] for lock in http.prepare()["locks"]} == {"kill", "rearm"}
    http.refused("post", "/execution/rearm", 422, typed="yes")
    assert not http.ok("post", "/execution/rearm", typed="RE-ARM")["kill"]["on"]
    assert {lock["id"] for lock in http.prepare()["locks"]} == {"rearm"}
    http.ok("post", "/accounts/{a}/execution/rearm", typed="RE-ARM")
    assert http.prepare()["locks"] == []


def test_a_kill_while_an_entry_is_on_its_way_cancels_it(http, broker):
    """The switch either comes before the claim, which then fails, or after it, and then the order is followed."""
    def place(body):
        answer = broker.accept(body)
        with closing(sqlite3.connect(http.db)) as connection, connection:
            connection.execute("UPDATE live_execution_state SET killed=1, killed_at='x' WHERE scope='global'")
        return answer
    broker.place = place
    sent = http.send()
    assert sent["state"] == "cancelled" and len(deleted(broker)) == 1
    http.ok("post", "/execution/rearm", typed="RE-ARM")
    broker.place = place
    assert http.send(SELL)["state"] == "accepted" and len(deleted(broker)) == 1       # an exit stays


def test_the_kill_engages_without_an_active_connection(http, broker):
    """The provider's one row of today's schema: disconnected, and then with no owner at all."""
    http.ok("post", "/brokers/schwab/disconnect")
    done = http.ok("post", "/execution/kill")
    assert done["killed"] and done["accounts"] == [] and done["status"]["kill"]["on"]
    http.ok("post", "/execution/rearm", typed="RE-ARM")
    http.ok("post", "/brokers/schwab/release", confirm=True)
    assert rows(http.db, "SELECT token_owner, connected_at FROM broker_bindings") == [(None, None)]
    assert http.ok("post", "/execution/kill")["status"]["kill"]["on"]
    activate(http.link(), rearm=False)
    assert "kill" in [lock["id"] for lock in http.confirm(http.prepare(), 423)["detail"]["locks"]] and broker.placed() == []


FAILURES = ["void", "accounts", "broker reads", "cancel request", "unexpected", "status"]


@pytest.mark.parametrize("failing", FAILURES)
def test_nothing_that_fails_after_it_takes_the_kill_back(http, broker, monkeypatch, failing):
    resting, review = http.send(), http.prepare()

    def broken(*_, **__):
        raise sqlite3.OperationalError("no such column: b.profile")
    with monkeypatch.context() as patch:
        if failing == "void":
            patch.setattr(live, "_void", broken)
        elif failing == "accounts":         # the second read, after the one for live-ledger.json
            real = live._reading

            def reading(path, asked=[]):
                asked.append(1)
                return broken() if len(asked) == 2 else real(path)
            patch.setattr(live, "_reading", reading)
        elif failing == "broker reads":
            broker.broken |= {ACCOUNT, ACCOUNT + "/orders", "/trader/v1/accounts/accountNumbers"}
        elif failing == "cancel request":
            broker.cancel = lambda order_id: httpx.ConnectTimeout("no answer")
        elif failing == "unexpected":
            patch.setattr(live, "_cancel_orders", broken)
        else:
            patch.setattr(live, "status", broken)
        done = http.ok("post", "/execution/kill")
    broker.broken.clear()
    assert done["killed"] and len(done["notes"]) == (3 if failing in ("void", "accounts", "status") else 2)
    assert rows(http.db, "SELECT killed FROM live_execution_state WHERE scope='global'") == [(1,)]
    assert rows(http.db, "SELECT rearm_needed FROM live_execution_state WHERE account IS NOT NULL") == [(1,)]
    assert http.saved(review["intent"]) == ("prepared" if failing == "void" else "void")
    if failing == "void":
        assert "kill" in [lock["id"] for lock in http.confirm(review, 423)["detail"]["locks"]]
    again = http.prepare(quantity=4)
    assert {lock["id"] for lock in again["locks"]} == {"kill", "rearm"}
    assert "kill" in [lock["id"] for lock in http.confirm(again, 423)["detail"]["locks"]]
    assert len(broker.placed()) == 1 and http.saved(resting["id"]) not in ("void", "rejected")


def test_every_reconnect_is_a_new_generation(http, broker):
    generations = lambda: live._load(http.db, http.owner, http.account)["generation"]
    seen = [generations()]
    http.ok("post", "/brokers/schwab/connect")              # asked twice while connected: nothing changed
    assert generations() == seen[0] and http.ok("get", "/execution")["accounts"][0]["active"]
    for _ in range(3):
        http.ok("post", "/brokers/schwab/disconnect")
        with pytest.raises(live.HTTPException, match="not connected"):
            generations()
        http.link()
        seen.append(generations())
        row, = http.ok("get", "/execution")["accounts"]
        assert not row["active"] and "connected again" in row["problem"]
    assert len(set(seen)) == 4


def test_a_kill_setting_cannot_be_rearmed(http, monkeypatch):
    monkeypatch.setenv("BULLWARD_LIVE_KILL_SWITCH", "1")
    assert "BULLWARD_LIVE_KILL_SWITCH" in http.refused("post", "/execution/rearm", 409, typed="RE-ARM")


def test_another_profile_can_kill_but_neither_sees_nor_rearms_these_accounts(http, broker, db):
    other = Http(db, "other@example.test")
    broker.rest(order())
    done = other.ok("post", "/execution/kill")
    assert done["accounts"] == [] and len(deleted(broker)) == 1
    other.refused("post", "/execution/rearm", 403, typed="RE-ARM")
    assert http.ok("get", "/execution")["kill"]["on"]
    assert not http.ok("post", "/execution/rearm", typed="RE-ARM")["kill"]["on"]
    assert {lock["id"] for lock in http.prepare()["locks"]} == {"rearm"}


def test_liquidate_lists_the_positions_and_sells_them(http, broker):
    names = resting(broker)
    broker.positions += [stock("NVDA", 0.5, 90.0), {**stock("TSLA", 0, -500.0), "shortQuantity": 3}]
    broker.place = broker.filled
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    assert [(row["instrument"], row["quantity"], row["value"]) for row in plan["positions"]] == [
        ("AAPL", 100, "19000.00"), (CALL, 2, "1000.00")]
    assert [row["instrument"] for row in plan["skipped"]] == ["NVDA", "TSLA"] and len(plan["cancels"]) == len(names)
    assert plan["confirm_text"] == "LIQUIDATE 4321" and deleted(broker) == []
    path, body = "/accounts/{a}/liquidate/confirm", dict(batch=plan["batch"])
    http.refused("post", path, 422, **body, typed="yes")
    assert "belongs to a liquidation" in http.refused("post", f"/orders/{plan['positions'][0]['intent']}/confirm", 409,
                                                      consent="0" * 64)
    http.ok("post", "/execution/kill")                      # it only stops entries
    done = http.ok("post", path, **body, typed="liquidate 4321")
    assert deleted(broker, names) == set(names.values())
    assert [(row["state"], row["filled_quantity"]) for row in done["orders"]] == [("filled", "100"), ("filled", "2")]
    assert [(b["orderType"], b["orderLegCollection"][0]["instruction"], b["orderLegCollection"][0]["quantity"])
            for b in broker.placed()] == [("MARKET", "SELL", 100), ("MARKET", "SELL_TO_CLOSE", 2)]
    http.ok("post", path, **body, typed="LIQUIDATE 4321")   # a repeated confirmation sends nothing
    assert len(broker.placed()) == 2


def test_liquidate_does_not_sell_what_an_open_order_still_claims(http, broker):
    broker.rest(order("SELL", quantity=100, price="250.00"))
    broker.cancel = lambda order_id: httpx.Response(500)
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert done["orders"][0]["state"] == "void" and "free to sell" in done["orders"][0]["events"][-1]["reason"]
    assert broker.placed() == []


# ------------------------------------------------------------------------------- activation, limits, preview, privacy

def test_activation_can_be_saved_while_the_code_stays_locked(linked, broker):
    typed = "ACTIVATE LIVE TRADING 4321"
    assert "limits" in linked.refused("post", "/accounts/{a}/execution/activate", 409, typed=typed)
    linked.ok("put", "/accounts/{a}/execution/limits", **LIMITS)
    linked.refused("post", "/accounts/{a}/execution/activate", 422, typed="yes")
    broker.broken.add(ACCOUNT)
    linked.refused("post", "/accounts/{a}/execution/activate", 503, typed=typed)
    broker.broken.clear()
    assert linked.ok("post", "/accounts/{a}/execution/activate", typed=typed)["active"]
    shown = linked.ok("get", "/execution")
    assert shown["locked"] and [lock["id"] for lock in shown["locks"] if not lock["open"]] == ["code", "setting"]
    assert shown["suggested_limits"]["options_allowed"] is False and shown["fees"] == {"option_per_contract": "0.65", "stock": "0"}
    # New limits need a new activation; the same ones do not.
    assert linked.ok("put", "/accounts/{a}/execution/limits", **LIMITS)["active"]
    assert not linked.ok("put", "/accounts/{a}/execution/limits", **{**LIMITS, "max_open_orders": 11})["active"]
    linked.ok("post", "/accounts/{a}/execution/activate", typed=typed)
    assert not linked.ok("post", "/accounts/{a}/execution/deactivate")["active"]


@pytest.mark.parametrize("changes", [dict(max_market_notional="5001"), dict(max_position_pct="101"), dict(max_open_orders=0),
                                     dict(daily_loss_pct="0"), dict(max_order_notional="-1"), dict(extra=1)])
def test_limits_are_bounded(linked, changes):
    linked.refused("put", "/accounts/{a}/execution/limits", 422, **{**LIMITS, **changes})


def test_the_preview_can_stop_an_entry_and_only_warns_about_an_exit(http, broker):
    broker.preview = lambda body: httpx.Response(200, json={"orderValidationResult": {
        "rejects": [{"activityMessage": f"Not allowed for {NUMBER}"}], "warns": [{"message": "Careful."}]}})
    review = http.prepare()
    assert failed(review) == {"schwab_preview"} and NUMBER not in str(review)
    review = http.prepare(SELL)
    assert review["can_confirm"] and "Careful." in str(review["warnings"]) and "Not allowed" in str(review["warnings"])
    broker.preview = lambda body: httpx.Response(404)
    review = http.prepare()
    assert review["can_confirm"] and "unavailable" in review["notice"]


def test_no_raw_broker_identifier_is_stored_logged_or_shown(http, broker, caplog):
    caplog.set_level("DEBUG")
    sent = http.send()
    order_id = str(broker.orders[-1]["orderId"])
    shown = str([sent, http.orders(), http.ok("get", "/accounts/{a}/reconcile"), http.ok("get", "/execution")])
    http.ok("post", f"/accounts/{{a}}/orders/{http.orders()['open'][0]['ref']}/cancel")
    stored = b"".join(path.read_bytes() for path in http.db.parent.glob(http.db.name + "*"))
    for secret in (order_id, NUMBER, HASH, "ACCESS-TOKEN-1"):
        assert secret not in shown and secret not in caplog.text and secret.encode() not in stored, secret


def test_unfinished_orders_are_read_through_the_index(db):
    seen = []
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        connection.set_trace_callback(seen.append)
        live._open_rows(connection, "lv_x")
        live._void(connection, "role='entry'", (), "x")
        connection.set_trace_callback(None)
        plans = [row["detail"] for sql in seen for row in connection.execute("EXPLAIN QUERY PLAN " + sql)]
    assert len(seen) == 2 and all("live_intents_open" in plan for plan in plans if "live_order_intents" in plan), plans


# ------------------------------------------------------------------------------- round 3: the review's probes

def ledger(http, intent):
    return rows(http.db, "SELECT state, filled_quantity, released_at IS NULL FROM live_order_intents WHERE id=?", intent)[0]


def test_an_exit_with_an_unclear_ending_keeps_its_quantity(http, broker):
    """H1: over at Schwab, but nobody knows how much was sold."""
    sent = http.send(SELL, quantity=100)
    broker.orders[-1].update(status="CANCELED", filledQuantity=None, remainingQuantity=None)
    assert http.state(sent["id"]) == "unknown"
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}
    row, = http.ok("get", "/accounts/{a}/reconcile")["unknown"]
    http.ok("post", f"/orders/{sent['id']}/resolve", resolution="settled", filled_quantity="0", typed=row["confirm_text"])
    assert http.send(SELL, quantity=100)["state"] == "accepted"


@pytest.mark.parametrize("held, free", [(100, 95), (200, 195)])
def test_an_order_that_could_not_be_recorded_does_not_trap_an_exit(http, broker, monkeypatch, held, free):
    """H2: its own quantity stays claimed, the rest can be sold at once, without a restart or another read."""
    broker.positions = [stock("AAPL", held, held * 190.0)]
    move = live._move

    def broken(db, row, state, *args, **values):
        if state == "accepted":
            raise sqlite3.OperationalError("database is locked")
        return move(db, row, state, *args, **values)
    with monkeypatch.context() as patch:
        patch.setattr(live, "_move", broken)
        lost = http.send(SELL)                      # 5
    broker.orders.clear()                           # and Schwab does not list it yet
    assert lost["state"] == "dispatching" and not +live._sending
    assert http.send(SELL, quantity=free)["state"] == "accepted"
    assert http.saved(lost["id"]) == "unknown"
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}


def test_an_order_being_sent_is_no_orphan(http, broker):
    """Neither the claim of another order nor a read takes an order that is on its way for a lost one."""
    states = []

    def place(body):
        http.orders()
        states.append(rows(http.db, "SELECT state FROM live_order_intents WHERE state<>'void'"))
        return broker.accept(body)
    broker.place = place
    assert http.send()["state"] == "accepted" and states == [[("dispatching",)]]


def test_a_failed_record_is_tried_again(http, broker, monkeypatch):
    move, tries = live._move, []

    def flaky(db, row, state, *args, **values):
        if state == "accepted" and not tries:
            tries.append(1)
            raise sqlite3.OperationalError("database is locked")
        return move(db, row, state, *args, **values)
    monkeypatch.setattr(live, "_move", flaky)
    assert http.send()["state"] == "accepted" and tries


def pull(http):
    with closing(sqlite3.connect(http.db)) as connection, connection:
        connection.execute("UPDATE live_execution_state SET killed=1, killed_at='x' WHERE scope='global'")


def test_a_kill_cancels_an_entry_that_schwab_does_not_list_yet(http, broker):
    """H3: the id in Schwab's answer is enough."""
    late = []

    def place(body):
        answer = broker.accept(body)
        late.append(broker.orders.pop())
        pull(http)
        return answer

    def cancel(order_id):
        late[0].update(status="CANCELED", remainingQuantity=0)
        broker.orders.append(late[0])
        return httpx.Response(200)
    broker.place, broker.cancel = place, cancel
    sent = http.send()
    assert deleted(broker) == [str(late[0]["orderId"])] and sent["state"] == "cancelled"


def test_a_kill_whose_cancel_is_refused_says_so(http, broker, monkeypatch):
    def place(body):
        pull(http)
        return broker.accept(body)
    broker.place, broker.cancel = place, lambda order_id: httpx.Response(500)
    sent = http.send()
    assert len(deleted(broker)) == 1 and "Cancel it at Schwab" in str(sent["events"])


@pytest.mark.parametrize("control", ["kill", "cancel-entries", "cancel-all", "cancel"])
@pytest.mark.parametrize("lag", [1, 99])
def test_the_controls_wait_for_an_order_that_is_not_listed_yet(http, broker, control, lag):
    """A bounded number of reads when its id is not remembered, as after a restart. Then the order is named as not cancelled,
    never left out."""
    sent = http.send()
    live._order_ids.clear()
    late, lists = [broker.orders.pop()], []

    def hook(request):
        if broker.latest_order_window(request):
            lists.append(1)
            if len(lists) > lag and late:
                broker.orders.append(late.pop())
    broker.hook = hook
    path, body = {"kill": ("/execution/kill", {}), "cancel": (f"/accounts/{{a}}/orders/{sent['broker_ref']}/cancel", {}),
                  "cancel-all": ("/accounts/{a}/orders/cancel-all", {"typed": "CANCEL ALL"})}.get(
        control, (f"/accounts/{{a}}/orders/{control}", {}))
    done = http.ok("post", path, **body)
    row, = (done["accounts"][0] if control == "kill" else done)["cancelled"]
    assert (row["intent"], row["ref"]) == (sent["id"], sent["broker_ref"])
    if lag == 1:
        assert row["ended"] and row["request"] == "accepted" and len(deleted(broker)) == 1
    else:
        assert not row["ended"] and row["request"] == "not_sent" and "cancel it there" in row["message"]
        assert deleted(broker) == [] and len(lists) == live.FOLLOW_READS


@pytest.mark.parametrize("failing", [2, 1])
def test_a_visible_order_does_not_wait_for_a_missing_one(http, broker, failing):
    """It is cancelled at the first list that has it, whatever becomes of the other reads."""
    sent = http.send()
    live._order_ids.clear()
    broker.orders.clear()
    for quantity in (1, 2):                                 # an order without an id hides nothing and is named
        broker.rest(order(quantity=quantity), orderId=None)
    visible, lists = broker.rest(order()), []

    def hook(request):
        if request.url.path == ACCOUNT + "/orders":
            broker.broken.discard(request.url.path)
            if broker.latest_order_window(request):
                lists.append(1)
                if len(lists) >= 2 if failing == 2 else len(lists) == 1:
                    broker.broken.add(request.url.path)
    broker.hook = hook
    done = http.ok("post", "/execution/kill")["accounts"][0]["cancelled"]
    assert deleted(broker) == [visible] and len([row for row in done if row["request"] == "unsent"]) == 2
    assert [row["request"] for row in done if row["intent"] == sent["id"]] == ["not_sent"]


def test_an_order_whose_answer_was_lost_is_named_too(http, broker):
    broker.place = lambda body: httpx.ReadTimeout("slow")
    lost = http.send()
    row, = http.ok("post", "/execution/kill")["accounts"][0]["cancelled"]
    assert (row["intent"], row["ref"], row["request"], row["ended"]) == (lost["id"], None, "not_sent", False)


@pytest.mark.parametrize("position, side, quantity, role", [
    (stock("AAPL", 10, 1900.0), "SELL", 100, "entry"), (stock("AAPL", 10, 1900.0), "SELL", 10, "exit"),
    ({**stock("AAPL", 0, -1900.0), "shortQuantity": 10}, "BUY", 100, "entry"),
    ({**stock("AAPL", 0, -1900.0), "shortQuantity": 10}, "BUY", 10, "exit")])
def test_an_outside_order_beyond_the_holding_adds_risk(http, broker, position, side, quantity, role):
    """M2"""
    broker.positions = [position]
    broker.rest(order(side, quantity=quantity, price="250.00"))
    assert [row["role"] for row in http.orders()["open"]] == [role]
    http.ok("post", "/execution/kill")
    assert len(deleted(broker)) == (role == "entry")


def test_a_holding_without_a_quantity_is_shown_as_unknown(http, broker):
    """M3: it neither breaks the view nor the kill."""
    broker.positions = [stock(), {"instrument": {"assetType": "EQUITY", "symbol": "AAPL"}}, stock("MSFT", 3, 900.0)]
    broker.rest(order(symbol="MSFT"))
    assert http.orders()["positions"] == [
        dict(instrument="AAPL", quantity=None, protected=None, free_to_sell=None),
        dict(instrument="MSFT", quantity="3", protected="0", free_to_sell="3")]
    assert failed(http.prepare(SELL)) == {"held"}
    assert http.ok("post", "/execution/kill")["accounts"][0]["cancelled"][0]["ended"]


@pytest.mark.parametrize("path, body", [("cancel-entries", {}), ("cancel-all", {"typed": "CANCEL ALL"})])
def test_a_refused_cancel_voids_nothing(linked, broker, monkeypatch, path, body):
    """M4: neither with a closed lock nor on a read-only account."""
    activate(linked)
    unlock(monkeypatch, code=False)
    review = linked.prepare()
    linked.refused("post", "/accounts/{a}/orders/" + path, 423, **body)
    assert linked.saved(review["intent"]) == "prepared"


def test_a_rearm_after_another_profiles_leaves_each_account_blocked(http, broker, db):
    """L4: the general switch, the activation and each account's own re-arm are three things."""
    http.ok("post", "/execution/kill")
    other = Http(db, "other@example.test")
    other.refused("post", "/execution/rearm", 403, typed="RE-ARM")
    assert not http.ok("post", "/execution/rearm", typed="RE-ARM")["kill"]["on"]
    row, = http.ok("get", "/execution")["accounts"]
    assert row["active"] and row["rearm_needed"]
    http.ok("post", "/accounts/{a}/execution/activate", typed="ACTIVATE LIVE TRADING 4321")
    review = http.prepare()
    assert {lock["id"] for lock in review["locks"]} == {"rearm"} and http.confirm(review, 423)
    assert other.call("post", f"/accounts/{http.account}/execution/rearm", typed="RE-ARM").status_code == 404
    http.refused("post", "/accounts/{a}/execution/rearm", 422, typed="yes")
    assert not http.ok("post", "/accounts/{a}/execution/rearm", typed="re-arm")["rearm_needed"]
    assert http.send()["state"] == "accepted"


def test_an_account_is_not_rearmed_under_the_kill_or_before_its_activation(http, broker):
    http.ok("post", "/execution/kill")
    assert "kill switch" in http.refused("post", "/accounts/{a}/execution/rearm", 409, typed="RE-ARM")
    http.ok("post", "/execution/rearm", typed="RE-ARM")
    http.ok("post", "/accounts/{a}/execution/deactivate")
    assert "Activate" in http.refused("post", "/accounts/{a}/execution/rearm", 409, typed="RE-ARM")


@pytest.mark.parametrize("report", [dict(filledQuantity=0, remainingQuantity=5), dict(filledQuantity=1, remainingQuantity=4),
                                    dict(filledQuantity=None, remainingQuantity=None),
                                    dict(status="REJECTED", filledQuantity=None, remainingQuantity=None)])
def test_a_filled_quantity_never_goes_back(http, broker, report):
    """H4"""
    sent = http.send()
    broker.orders[-1].update(filledQuantity=3, remainingQuantity=2)
    http.orders()
    assert ledger(http, sent["id"]) == ("partial", "3", 1)
    broker.orders[-1].update(orderActivityCollection=[], **report)
    http.orders()
    state, filled, unreleased = ledger(http, sent["id"])
    assert (filled, unreleased) == ("3", 1)
    assert state == ("partial" if report.get("filledQuantity") is None and "status" not in report else "unknown")
    broker.orders[-1].update(status="WORKING", filledQuantity=4, remainingQuantity=1)
    http.orders()
    assert ledger(http, sent["id"]) == ("partial", "4", 1)          # a clear report settles it again


def test_an_order_without_an_id_is_no_match(http, broker):
    """M1"""
    broker.place = lambda body: httpx.ReadTimeout("slow")
    lost = http.send()
    broker.rest(order(price="190.00"), orderId=None)
    typed = http.ok("get", "/accounts/{a}/reconcile")["unknown"][0]["confirm_text"]
    http.refused("post", f"/orders/{lost['id']}/resolve", 422, resolution="matched", ref=None, typed=typed)
    assert http.saved(lost["id"]) == "unknown"


def test_a_part_of_a_contract_cannot_be_settled(http, broker):
    """L5.5"""
    broker.positions = [contract()]
    sent = http.send(dict(side="sell", instrument=CALL, quantity=2, order_type="limit", limit_price="5"))
    broker.orders[-1].update(status="CANCELED", filledQuantity=None, remainingQuantity=None)
    typed = http.ok("get", "/accounts/{a}/reconcile")["unknown"][0]["confirm_text"]
    path = f"/orders/{sent['id']}/resolve"
    http.refused("post", path, 422, resolution="settled", filled_quantity="0.5", typed=typed)
    assert http.ok("post", path, resolution="settled", filled_quantity="1", typed=typed)["state"] == "cancelled"


def test_a_sell_that_fills_between_the_two_reads_is_not_sold_twice(http, broker, clock):
    """M6: Schwab's positions still show what its orders say is sold, whoever sold it."""
    http.send(SELL, quantity=100)
    broker.orders[-1].update(broker.fill(100))
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}           # and the ledger knows it by now
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}
    clock.advance(live.POSITIONS_LAG.total_seconds() + 1)
    assert http.prepare(SELL, quantity=1)["can_confirm"]                # by then the positions are Schwab's last word
    broker.positions = []
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}


@pytest.mark.parametrize("time", [None, "now", "old"])
def test_an_outside_fill_before_the_first_read_counts(http, broker, clock, time):
    """One read is enough: a fill that the positions may be without is taken off them. One from long ago is in them."""
    when = None if time is None else clock.text(3600 * (time == "old"))
    broker.rest(order("SELL", quantity=60, price="190.00"), **broker.fill(60, time=when))
    restart(http)
    before = broker.reads.count(ACCOUNT)
    review = http.prepare(SELL, quantity=41)
    assert broker.reads.count(ACCOUNT) - before == 1
    assert failed(review) == (set() if time == "old" else {"held"}) and http.prepare(SELL, quantity=40)["can_confirm"]


def test_an_entry_reads_again_while_a_fill_can_be_new(http, broker, clock):
    """Its exposure needs a buy that filled between the two requests in one of them."""
    broker.rest(order(quantity=5, price="190.00"), **broker.fill(5))
    before = broker.reads.count(ACCOUNT)
    http.prepare()
    assert broker.reads.count(ACCOUNT) - before == 2


def test_a_sell_that_fills_after_the_positions_were_read_counts(http, broker):
    """In the order list of the same read it is over already."""
    late = broker.rest(order("SELL", quantity=40, price="190.00"))
    broker.positions = [stock("AAPL", 40, 7600.0)]
    http.orders()

    def hook(request):
        if request.url.path == ACCOUNT + "/orders":
            broker.order(late).update(broker.fill(40))
    broker.hook = hook
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}


def test_a_fill_time_in_the_future_does_not_block_a_holding_for_long(http, broker, clock):
    broker.rest(order("SELL", quantity=60, price="190.00"), **broker.fill(60, time=clock.text(-5 * 3600)))
    assert failed(http.prepare(SELL, quantity=41)) == {"held"}
    clock.advance(LAG + 1)
    assert http.prepare(SELL, quantity=100)["can_confirm"]


def test_a_sell_needs_the_complete_order_list(http, broker, monkeypatch):
    """M7: an order that is not in the list could claim the holding."""
    monkeypatch.setattr(schwab_accounts, "MAX_ORDERS", 1)
    broker.rest(order("SELL", quantity=1, price="250.00"))
    review = http.prepare(SELL, quantity=1)
    assert failed(review) == {"held"} and "part of the orders" in str(review["gates"])


def exposure(*orders):
    held = Position("AAPL", "equity", market_value=Decimal(39500))
    return live._exposure(live.Facts(datetime.now(UTC), positions=(held,), orders=orders), [])


def outside(**changes):
    row = dict(broker_order_id="1", ref="r", symbol="AAPL", side="BUY", quantity=Decimal(1), filled=Decimal(0), remaining=Decimal(1),
               limit_price=Decimal(5), stop_price=None, raw_status="WORKING", outcome="working", entered_at=None)
    return Order(**{**row, **changes})


def test_exposure_needs_real_prices_and_uses_the_contracts_multiplier():
    """M5"""
    assert exposure(outside())["AAPL"] == 39505
    for changes in (dict(limit_price=Decimal(-50)), dict(limit_price=Decimal(0)), dict(limit_price=None),
                    dict(remaining=Decimal(-1), quantity=Decimal(-1))):
        assert exposure(outside(**changes)) is None
    odd = dict(symbol="SPY1  270115C00600000", side="BUY_TO_OPEN", remaining=Decimal(10), asset_type="option", underlying="SPY")
    for multiplier, value in ((None, 5000), (Decimal(100), 5000), (Decimal(150), 7500), (Decimal(0), 5000)):
        assert exposure(outside(**odd, multiplier=multiplier))["SPY"] == value
    legs = (Leg("SPY1  270115C00600000", "option", "BUY_TO_OPEN", Decimal(2), "SPY", multiplier=Decimal(10)),)
    assert exposure(outside(legs=legs)) is None


def test_nothing_is_previewed_before_the_startup_check(http, broker):
    """L2"""
    live._ready.clear()
    before = len(broker.writes)
    review = http.prepare()
    assert [lock["id"] for lock in review["locks"]] == ["recovery"] and len(broker.writes) == before
    assert http.ok("get", "/execution")["locked"]


def test_an_account_without_option_approval_buys_none():
    """L5.3"""
    assert not live._options_approved("NONE") and not live._options_approved("0") and live._options_approved(None)


# ------------------------------------------------------------------------------- round 4: what the order ticket reads

def shown_free(http, name="AAPL"):
    """The number in the view, after the exit check agreed: that many can be sold and not one more."""
    free, = [row["free_to_sell"] for row in http.orders()["positions"] if row["instrument"] == name]
    for quantity in {1, *([] if free is None else [int(free), int(free) + 1])} - {0}:
        assert ("held" in failed(http.prepare(SELL, instrument=name, quantity=quantity, limit_price=None, order_type="market"))
                ) == (free is None or quantity > int(free)), (free, quantity)
    return free


def test_the_view_shows_what_an_exit_may_sell(http, broker, clock):
    broker.positions = [stock("AAPL", 100.5, 19095.0), contract()]
    assert (shown_free(http), shown_free(http, CALL)) == ("100", "2")
    broker.rest(order("SELL", quantity=30, price="250.00"))             # an outside one
    broker.rest(order("SELL", "MSFT", quantity=9, price="900.00"))
    broker.rest(order("BUY", quantity=7, price="100.00"))
    broker.rest(order("SELL_TO_CLOSE", CALL, 2, price="9.00"))
    assert (shown_free(http), shown_free(http, CALL)) == ("70", "0")
    http.send(SELL, quantity=20)                                        # our own, listed
    clock.advance(61)
    assert shown_free(http) == "50"
    lose(broker, copies=0)
    http.send(SELL, quantity=10, order_type="market", limit_price=None)     # and one with a lost answer
    assert shown_free(http) == "40"


def test_what_was_sold_just_now_is_not_free(http, broker, clock):
    broker.place = broker.filled
    http.send(SELL, quantity=60)
    assert shown_free(http) == "40"                                     # the positions still show 100
    broker.positions = [stock("AAPL", 40, 7600.0)]
    clock.advance(live.POSITIONS_LAG.total_seconds() + 1)
    assert shown_free(http) == "40"


def test_more_claims_than_holdings_leave_nothing_free(http, broker):
    broker.rest(order("SELL", quantity=130, price="250.00"))
    assert shown_free(http) == "0"
    broker.orders.clear()
    broker.positions = [{**stock(), "shortQuantity": 5}]
    assert shown_free(http) == "0"


@pytest.mark.parametrize("unclear", ["part of the orders", "no orders", "a sell without a quantity"])
def test_what_is_free_is_unknown_without_every_order(http, broker, monkeypatch, unclear):
    broker.rest(order("SELL", quantity=1, price="250.00"))
    if unclear == "part of the orders":
        monkeypatch.setattr(schwab_accounts, "MAX_ORDERS", 1)
    elif unclear == "no orders":
        broker.broken.add(ACCOUNT + "/orders")
    else:
        broker.orders[-1].update(quantity=None, remainingQuantity=None)
        del broker.orders[-1]["orderLegCollection"][0]["quantity"]
    view = http.orders()
    assert [(row["quantity"], row["free_to_sell"]) for row in view["positions"]] == [("100", None)]
    assert view["positions_read"] and not http.prepare(SELL, quantity=1)["can_confirm"]


def test_the_view_says_when_schwab_left_the_positions_out(http, broker):
    """N8: no position and an unknown list look the same in ``positions``."""
    broker.positions = []
    assert (http.orders()["positions_read"], http.orders()["positions"]) == (True, [])
    broker.positions = None
    view = http.orders()
    assert (view["positions_read"], view["positions"], view["read"]) == (False, [], True)
    broker.rest(order())
    assert http.ok("post", "/accounts/{a}/orders/cancel-entries")["positions_read"] is False
    broker.positions = []
    broker.broken.add(ACCOUNT)
    assert http.orders()["positions_read"] is False


def can_cancel(http):
    """What the status says, after a cancel agreed."""
    said, = [row["can_cancel"] for row in http.ok("get", "/execution")["accounts"]]
    assert (http.call("post", "/accounts/{a}/orders/cancel-entries").status_code == 200) == said
    return said


@pytest.mark.parametrize("code, setting", [(True, True), (True, False), (False, True), (False, False)])
def test_the_status_says_whether_a_cancel_is_possible(linked, monkeypatch, code, setting):
    unlock(monkeypatch, code=code, setting=setting)
    assert can_cancel(linked) == (code and setting)                     # with neither activation nor limits
    assert linked.ok("put", "/accounts/{a}/execution/limits", **LIMITS)["can_cancel"] == (code and setting)


def test_a_cancel_needs_neither_the_activation_nor_a_released_kill_switch(http):
    http.ok("post", "/execution/kill")
    assert can_cancel(http)
    assert http.ok("post", "/accounts/{a}/execution/deactivate")["can_cancel"] and can_cancel(http)
    live._ready.clear()
    assert can_cancel(http)
    assert {lock["id"] for lock in http.prepare(SELL)["locks"]} == {"account", "recovery"}


def test_a_read_only_account_can_cancel_only_when_it_traded_before(db, broker, monkeypatch):
    unlock(monkeypatch)
    http = Http(db, "owner@example.test").link("retirement")
    assert not can_cancel(http)
    http.ok("put", "/accounts/{a}/class", account_class="taxable")
    http.ok("post", "/brokers/schwab/refresh")
    activate(http)
    http.ok("put", "/accounts/{a}/class", account_class="retirement")
    assert can_cancel(http)


def test_an_account_without_a_connection_is_not_listed_and_cannot_cancel(http):
    http.ok("post", "/brokers/schwab/disconnect")
    assert http.ok("get", "/execution")["accounts"] == []
    assert http.call("post", "/accounts/{a}/orders/cancel-entries").status_code == 409


def test_liquidate_says_how_far_its_open_list_can_be_trusted(http, broker, clock):
    def run(typed=None):
        plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
        return http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    before = clock.now()
    done = run()
    assert (done["read"], done["complete"], done["positions_read"]) == (True, True, True)
    assert before <= datetime.fromisoformat(done["as_of"]) <= clock.now()
    control = http.ok("post", "/accounts/{a}/orders/cancel-all", typed="CANCEL ALL")
    assert {"read", "complete", "message", "as_of", "open", "positions", "positions_read"} <= set(done) & set(control)

    def place(body):                # from here on Schwab does not give its orders
        broker.broken.add(ACCOUNT + "/orders")
        return broker.accept(body)
    broker.place = place
    done = run()
    assert (done["read"], done["complete"], done["open"]) == (False, False, []) and done["message"]


@pytest.mark.parametrize("change, words", [
    ("sold", "This account holds no AAPL to sell"), ("claimed", "Only 0 of 100 are free to sell"),
    ("unread", "Schwab's positions and orders could not be read just now"), ("closed", "regular hours only"),
    ("setting", "BULLWARD_LIVE_EXECUTION is not 1"), ("activation", "The account was switched off")])
def test_a_sale_that_is_not_sent_names_the_check_it_failed(http, broker, clock, monkeypatch, change, words):
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    cancel_orders = live._cancel_orders

    async def then(*args, **values):    # it changes after the cancels, before the first sale
        done = await cancel_orders(*args, **values)
        if change == "sold":
            broker.positions = []
        elif change == "claimed":
            broker.rest(order("SELL", quantity=100, price="250.00"))
        elif change == "unread":
            broker.broken.add(ACCOUNT)
        elif change == "closed":
            monkeypatch.setattr(live, "_regular_hours", lambda now: False)
        elif change == "setting":
            unlock(monkeypatch, setting=False)
        else:
            live.deactivate(http.db, http.owner, http.account)
        return done
    monkeypatch.setattr(live, "_cancel_orders", then)
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    sale, = done["orders"]
    assert sale["state"] == "void" and words in sale["events"][-1]["reason"], sale["events"]
    assert broker.placed() == []


# ------------------------------------------------------------------------------- round 5: positions that lag behind the fills

LAG = live.POSITIONS_LAG.total_seconds()


def free(http):
    """What the view says is free. ``shown_free`` checks that a ticket agrees."""
    return next((row["free_to_sell"] for row in http.orders()["positions"]), "0")


def restart(http):
    for memory in (live._sales, live._looked, live._order_ids, live._ready):
        memory.clear()
    live.recover(http.db)


def hold(broker, quantity):
    broker.positions = [stock("AAPL", quantity, quantity * 190.0)] if quantity else []


def held_gate(review):
    return next(gate["message"] for gate in review["gates"] if gate["code"] == "held")


@pytest.mark.parametrize("after", [0, 11, 60, LAG - 5])
def test_shares_sold_here_are_not_sold_again_while_the_positions_lag(http, broker, clock, after):
    """N1 A: Schwab filled our sell of everything, and its positions still show the shares."""
    sent = http.send(SELL, quantity=100)
    broker.orders[-1].update(broker.fill(100))
    assert http.state(sent["id"]) == "filled"
    clock.advance(after)
    review = http.prepare(SELL, quantity=100)
    assert failed(review) == {"held"} and len(broker.placed()) == 1
    seconds = int(re.search(r"Try again in (\d+) seconds?, or sell at Schwab", held_gate(review))[1])
    assert LAG - after - 5 <= seconds <= LAG - after + 1
    clock.advance(seconds)
    assert http.send(SELL, quantity=100)["state"] == "accepted"         # never blocked beyond the bound


FILLS = {"no time": lambda clock: {}, "a fill time": lambda clock: broker_fill(clock.text(12)),
         "a close time": lambda clock: {"closeTime": clock.text(12)}, "a time ahead of ours": lambda clock: broker_fill(clock.text(-18000)),
         "days old, without a time": lambda clock: dict(enteredTime=clock.text(4 * 86400), duration="GOOD_TILL_CANCEL"),
         "entered this morning, without a time": lambda clock: dict(enteredTime=clock.text(1200))}


def broker_fill(time):
    return {name: value for name, value in FakeSchwab.fill(100, time=time).items() if name == "orderActivityCollection"}


@pytest.mark.parametrize("stated", FILLS)
def test_an_outside_sell_counts_until_the_positions_can_show_it(http, broker, clock, stated):
    """N1 B: with or without the time of its fill. What was not seen to be old is taken for new, once."""
    broker.rest(order("SELL", quantity=100, price="190.00"), status="FILLED", filledQuantity=100, remainingQuantity=0)
    broker.orders[-1].update(FILLS[stated](clock))
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}
    clock.advance(LAG - 30)
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}
    clock.advance(31)
    assert http.prepare(SELL, quantity=100)["can_confirm"]


@pytest.mark.parametrize("stated", [dict(orderActivityCollection=FakeSchwab.fill(100, time="2026-12-23T14:30:00+0000")["orderActivityCollection"]),
                                    dict(closeTime="2026-12-23T14:30:00+0000"), dict(enteredTime="2026-12-21T15:00:00+0000")])
def test_a_sell_from_long_ago_blocks_nothing(http, broker, stated):
    """Its fill time, its close time, or the end of the day it was good for, at the first read after a start."""
    restart(http)
    broker.rest(order("SELL", quantity=100, price="190.00"), status="FILLED", filledQuantity=100, remainingQuantity=0, **stated)
    assert http.prepare(SELL, quantity=100)["can_confirm"]


def test_a_time_that_our_own_reads_contradict_is_not_believed(http, broker, clock):
    """Eastern time written as UTC: the order was open a moment ago, so it cannot have filled five hours earlier."""
    broker.rest(order("SELL", quantity=100, price="190.00"))
    assert free(http) == "0"
    broker.orders[-1].update(broker.fill(100, time=clock.text(5 * 3600)))
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}


def test_the_refusal_names_every_reason(http, broker):
    broker.rest(order("SELL", quantity=30, price="250.00"))
    broker.rest(order("SELL", quantity=20, price="190.00"), **broker.fill(20))
    message = held_gate(http.prepare(SELL, quantity=51))
    assert message.startswith("Only 50 of 100 are free to sell. Other sell orders or an unsettled order claim the rest. 20 were sold")


def test_a_later_read_of_the_positions_releases_the_rest_at_once(http, broker, clock):
    hold(broker, 200)
    http.send(SELL, quantity=100)
    broker.orders[-1].update(broker.fill(100))
    assert free(http) == "100"                      # the part that is free in any case
    hold(broker, 100)
    clock.advance(3)
    assert free(http) == "100"                      # proven: 200 before, 100 sold, 100 left
    hold(broker, 200)
    assert free(http) == "100"                      # an older answer of Schwab's changes nothing
    hold(broker, 0)
    assert "holds no AAPL" in held_gate(http.prepare(SELL, quantity=1))


def test_a_sell_that_the_positions_show_before_the_orders_do(http, broker, clock):
    """A holding that shrank before any sell was listed proves nothing about the sell, so the rest waits for the bound."""
    hold(broker, 200)
    http.send(SELL, quantity=100)
    late = broker.orders.pop()
    hold(broker, 100)
    assert free(http) == "0"                        # it may still be open
    broker.orders.append({**late, **broker.fill(100)})
    assert free(http) == "0"
    clock.advance(LAG + 1)
    assert free(http) == "100"


def test_partial_fills_are_counted_once(http, broker, clock):
    sent = http.send(SELL, quantity=60)
    for filled, shown, left in ((20, 100, "40"), (40, 100, "40"), (40, 80, "40"), (40, 60, "40"), (60, 60, "40"), (60, 40, "40")):
        done = dict(broker.fill(filled), **({} if filled == 60 else dict(status="WORKING", remainingQuantity=60 - filled)))
        broker.orders[-1].update(done)
        hold(broker, shown)
        assert free(http) == left, (filled, shown)
        clock.advance(5)
    assert ledger(http, sent["id"])[:2] == ("filled", "60")


def test_two_sells_that_fill_close_together(http, broker, clock):
    hold(broker, 200)
    broker.place = lambda body: broker.accept(body, **broker.fill(50, time=clock.text()))
    http.send(SELL, quantity=50)
    clock.advance(20)
    http.send(SELL, quantity=50)
    for shown in (200, 150, 100, 150):              # with neither, one and both of them
        hold(broker, shown)
        assert free(http) == "100", shown
    clock.advance(LAG - 15)                         # the first one must be in by now, the second need not be
    restart(http)                                   # and nothing is remembered of the reads before
    hold(broker, 150)
    assert free(http) == "100"


@pytest.mark.parametrize("shown, left", [(200, 100), (100, 100), (300, 200), (50, 50)])
def test_a_buy_in_between_proves_nothing(http, broker, clock, shown, left):
    """200 held, 100 sold, 100 bought: 200 are left. Schwab may show either one, both or neither."""
    hold(broker, 200)
    http.send(SELL, quantity=100)
    broker.orders[-1].update(broker.fill(100))
    broker.rest(order(quantity=100, price="190.00"), **broker.fill(100))
    hold(broker, shown)
    assert free(http) == str(left) and left <= 200
    clock.advance(LAG + 1)
    assert free(http) == str(shown)


@pytest.mark.parametrize("time", [True, False])
def test_a_restart_keeps_shares_that_were_just_sold(http, broker, clock, time):
    http.send(SELL, quantity=100)
    broker.orders[-1].update(broker.fill(100, time=clock.text() if time else None))
    http.orders()
    restart(http)
    assert failed(http.prepare(SELL, quantity=1)) == {"held"}
    clock.advance(LAG + 1)
    assert http.prepare(SELL, quantity=100)["can_confirm"]


def test_shares_that_left_without_an_order_prove_no_sell(http, broker, clock):
    """100 were moved to another broker. The sell of the other 100 must not be taken for what made the holding smaller."""
    hold(broker, 200)
    assert free(http) == "200"
    clock.advance(600)
    hold(broker, 100)
    assert free(http) == "100"
    http.send(SELL, quantity=100)
    broker.orders[-1].update(broker.fill(100))
    assert free(http) == "0"


def test_a_filled_sell_that_names_nothing_blocks_every_holding_for_a_while(http, broker, clock):
    broker.rest(order("SELL", quantity=5), **broker.fill(5))
    del broker.orders[-1]["orderLegCollection"][0]["instrument"]["symbol"]
    assert free(http) == "0"
    clock.advance(LAG + 1)
    assert free(http) == "100"


def test_an_outside_sell_that_ended_without_a_clear_report_counts_in_full(http, broker, clock):
    hold(broker, 200)
    broker.rest(order("SELL", quantity=60), status="CANCELED", filledQuantity=None, remainingQuantity=None)
    assert free(http) == "140"
    clock.advance(LAG + 1)
    assert free(http) == "200"


def test_liquidate_sells_only_what_is_provably_left(http, broker, clock):
    hold(broker, 200)
    broker.place = broker.filled
    http.send(SELL, quantity=150)
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")           # the positions still show 200
    assert [(row["quantity"], row["value"]) for row in plan["positions"]] == [(50, "9500.00")]
    assert plan["skipped"][0]["quantity"] == "150" and "sell at Schwab" in plan["skipped"][0]["reason"]
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert done["orders"][0]["state"] == "filled" and [body["orderLegCollection"][0]["quantity"] for body in broker.placed()] == [150, 50]
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    assert plan["positions"] == [] and plan["batch"] is None
    clock.advance(LAG + 1)
    hold(broker, 3)
    assert [row["quantity"] for row in http.ok("post", "/accounts/{a}/liquidate/prepare")["positions"]] == [3]


def test_a_fill_after_the_plan_stops_the_liquidation_of_those_shares(http, broker, clock):
    broker.rest(order("SELL", quantity=100, price="250.00"))
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")

    def race(order_id):         # it fills while the cancel is on its way
        broker.order(order_id).update(broker.fill(100))
        return httpx.Response(200)
    broker.cancel = race
    done = http.ok("post", "/accounts/{a}/liquidate/confirm", batch=plan["batch"], typed=plan["confirm_text"])
    assert done["orders"][0]["state"] == "void" and "or sell at Schwab" in done["orders"][0]["events"][-1]["reason"]
    assert broker.placed() == []


def position(quantity):
    return (Position("AAPL", "equity", long_quantity=Decimal(quantity)),) if quantity else ()


@pytest.mark.parametrize("seed", range(40))
def test_no_order_of_events_frees_more_than_is_held(seed):
    """A random account: outside sells and buys that fill in parts, positions that show each fill up to the bound later and in
    any order, times that Schwab states or not, reads that arrive late, buys that the order list has late or that it reports
    smaller again, steps of our clock, and restarts. What is free never exceeds what is really held and unclaimed, and it is all
    of it once every fill is older than the bound."""
    rng, now = random.Random(seed), datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
    lag, moment, start = live.POSITIONS_LAG, [now], rng.randrange(0, 300)
    orders, fills, late = [], [], None          # fills: (signed units, at, shown from), in Schwab's time
    jumped = [timedelta(0)]                     # our clock minus Schwab's, which is ``moment``
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(live, "_now", lambda: moment[0] + jumped[0])
        patch.setattr(live, "monotonic", lambda: moment[0].timestamp(), raising=False)
        patch.setattr(live, "_sales", {})
        patch.setattr(live, "_looked", {})

        def listed(item):
            if item["side"] == "BUY" and rng.random() < 0.1:        # an older report of it
                item = {**item, "fills": item["fills"][:-1], "over": False}
            sold = sum(units for units, _ in item["fills"])
            over = item["over"] or sold == item["quantity"]
            stated = tuple(Fill(Decimal(units), Decimal(1), at if item["timed"] else None) for units, at in item["fills"])
            return outside(ref=item["ref"], side=item["side"], quantity=Decimal(item["quantity"]), filled=Decimal(sold),
                           remaining=Decimal(0 if over else item["quantity"] - sold), fills=stated, entered_at=item["at"],
                           raw_status="FILLED" if sold == item["quantity"] else "CANCELED" if over else "WORKING",
                           outcome="known" if over else "working", duration="GOOD_TILL_CANCEL",
                           closed_at=item["fills"][-1][1] if over and item["closes"] and item["fills"] else None)

        def true():
            return start + sum(units for units, _, _ in fills)

        def read():
            begun, ours = moment[0], moment[0] + jumped[0]
            shown = start + sum(units for units, _, seen in fills if seen <= begun)
            moment[0] += timedelta(milliseconds=200)
            step(0.3)                                       # something may happen between the two requests
            seen = [item for item in orders if item["side"] == "SELL" or item["at"] + item["unlisted"] <= moment[0]]
            return live.Facts(ours, positions=position(max(shown, 0)), orders=tuple(map(listed, seen)), orders_complete=True,
                              ahead=jumped[0])

        def step(chance=1.0):
            if rng.random() > chance:
                return
            working = [item for item in orders if not item["over"] and sum(units for units, _ in item["fills"]) < item["quantity"]]
            claimed = sum(item["quantity"] - sum(units for units, _ in item["fills"]) for item in working if item["side"] == "SELL")
            action = rng.choice(("sell", "buy", "fill", "fill", "fill", "cancel"))
            if action in ("sell", "buy") and (action == "buy" or true() - claimed > 0):
                quantity = rng.randint(1, true() - claimed if action == "sell" else 100)
                orders.append(dict(ref=f"r{len(orders)}", side=action.upper(), quantity=quantity, fills=[], over=False, at=moment[0],
                                   timed=rng.random() < 0.6, closes=rng.random() < 0.5,
                                   unlisted=timedelta(seconds=rng.choice((0, 0, 5, 60)))))
            elif action == "fill" and working:
                item = rng.choice(working)
                units = rng.randint(1, item["quantity"] - sum(units for units, _ in item["fills"]))
                item["fills"].append((units, moment[0]))
                shown = moment[0] + lag * rng.choice((0, rng.random(), 0.999))
                fills.append((-units if item["side"] == "SELL" else units, moment[0], shown))
            elif action == "cancel" and working and rng.random() < 0.3:
                rng.choice(working)["over"] = True

        def check(facts, settled=False):
            live._learn("a", facts, {})
            free = live._free_to_sell(facts, "a", "AAPL", [], live._now())
            claimed = live._working_sells(facts.orders, "AAPL")
            assert (free is None) is bool(jumped[0])        # no exit while our clock is off
            assert free is None or 0 <= free <= max(true() - claimed, 0), (seed, free, true(), claimed)
            if settled:
                assert free == max(true() - claimed, 0), (seed, free, true(), claimed)
        for _ in range(60):
            step()
            moment[0] += timedelta(seconds=rng.choice((0, 0.5, 5, 30, 100)))
            if rng.random() < 0.1:
                live._sales.clear()
                live._looked.clear()
            if rng.random() < 0.1:                          # our clock is set, to a wrong time or to the right one
                jumped[0] = timedelta(seconds=rng.choice((0, 0, 0, 150, -150, 4000, -4000)))
            if late is not None:                            # the answer of a read that began earlier
                live._learn("a", late, {})
                late = None
            facts = read()
            if rng.random() < 0.2:
                late = facts
            else:
                check(facts)
        jumped[0] = timedelta(0)
        live._learn("a", read(), {})
        rng.random = lambda: 1.0                            # nothing happens any more
        moment[0] += lag + timedelta(seconds=1)
        check(read(), settled=True)


# ------------------------------------------------------------------------------- round 5: orders Schwab stopped listing

@pytest.mark.parametrize("ticket, days, seconds, over", [
    (dict(STOP, time_in_force="gtc"), 60, 0, False), (dict(STOP, time_in_force="gtc"), 181, 0, True),
    (STOP, 0, 6 * 3600, False), (STOP, 0, 6 * 3600 + 145, True), (BUY, 0, 6 * 3600, False), (BUY, 0, 6 * 3600 + 145, True)])
def test_an_order_that_schwab_no_longer_lists_waits_for_the_owner(http, broker, clock, ticket, days, seconds, over):
    """N2: a stop older than Schwab's list, and a day order after its session. Its quantity stays reserved until the owner
    says what happened to it."""
    sent = http.send(ticket, quantity=5)
    broker.orders.clear()
    before = broker.reads.count(ACCOUNT + "/orders")
    assert http.state(sent["id"]) == "accepted" and broker.reads.count(ACCOUNT + "/orders") == before + 1
    clock.advance(days * 86400 + seconds)
    before = broker.reads.count(ACCOUNT + "/orders")
    assert http.state(sent["id"]) == ("unknown" if over else "accepted")
    assert broker.reads.count(ACCOUNT + "/orders") - before == (4 + live.FOLLOW_READS - 1 if over else 4)
    if ticket is not BUY:
        assert http.orders()["positions"][0]["free_to_sell"] == "95"
    if over:
        row, = http.ok("get", "/accounts/{a}/reconcile")["unknown"]
        assert row["resolutions"] == ["settled"] and "no longer lists" in row["events"][-1]["reason"]
        http.ok("post", f"/orders/{sent['id']}/resolve", resolution="settled", filled_quantity="0", typed=row["confirm_text"])
        assert http.saved(sent["id"]) == "cancelled" and http.orders()["positions"][0]["free_to_sell"] == "100"


@pytest.mark.parametrize("doubt", ["it comes back", "a part of the orders", "no orders"])
def test_a_missing_order_is_given_up_only_after_several_complete_lists(http, broker, clock, monkeypatch, doubt):
    sent = http.send(STOP)
    row, lists = broker.orders.pop(), []
    clock.advance(7 * 3600)

    def hook(request):
        if broker.latest_order_window(request):
            lists.append(1)
            if doubt == "it comes back" and len(lists) == live.FOLLOW_READS:
                broker.orders.append(row)
    broker.hook = hook
    if doubt == "a part of the orders":
        monkeypatch.setattr(schwab_accounts, "MAX_ORDERS", 0)
    elif doubt == "no orders":
        broker.broken.add(ACCOUNT + "/orders")
    assert http.state(sent["id"]) == ("working" if doubt == "it comes back" else "accepted")


def test_the_kill_does_not_wait_for_a_missing_old_order(http, broker, clock):
    """The first list is enough to cancel what it shows."""
    http.send()
    broker.orders.clear()
    clock.advance(7 * 3600)
    entry, lists = broker.rest(order()), []
    broker.hook = lambda request: lists.append(len(deleted(broker))) if broker.latest_order_window(request) else None
    http.ok("post", "/execution/kill")
    assert deleted(broker) == [entry] and lists[:2] == [0, 1]


# ------------------------------------------------------------------------------- round 5: missing numbers, ids, roles, exposure

def test_a_plan_never_shows_a_missing_value_as_zero(http, broker):
    """M3 of the UI review: no value, one of two rows without one, a whole one, and a holding without a quantity."""
    nothing = stock("AAPL", 10)
    del nothing["marketValue"]
    half = stock("MSFT", 4, 800.0), {**stock("MSFT", 6), "marketValue": None}
    broker.positions = [nothing, *half, stock("NVDA", 2, 300.0), {"instrument": {"assetType": "EQUITY", "symbol": "TSLA"}}]
    plan = http.ok("post", "/accounts/{a}/liquidate/prepare")
    assert [(row["instrument"], row["quantity"], row["value"]) for row in plan["positions"]] == [
        ("AAPL", 10, None), ("MSFT", 10, None), ("NVDA", 2, "300.00")]
    assert [(row["instrument"], row["quantity"]) for row in plan["skipped"]] == [("TSLA", None)]


def unlisted(broker):
    """Schwab takes orders and does not list them until they are cancelled. Returns the hidden ones."""
    hidden = []

    def place(body):
        answer = broker.accept(body)
        hidden.append(broker.orders.pop())
        return answer

    def cancel(order_id):
        row = next(row for row in hidden if str(row["orderId"]) == order_id)
        broker.orders.append({**row, "status": "CANCELED", "remainingQuantity": 0})
        return httpx.Response(200)
    broker.place, broker.cancel = place, cancel
    return hidden


@pytest.mark.parametrize("control", ["kill", "cancel-entries", "cancel-all", "cancel"])
def test_an_accepted_entry_is_cancelled_before_schwab_lists_it(http, broker, caplog, control):
    """N3: by the id in Schwab's answer, which stays in memory only."""
    hidden, sent = unlisted(broker), None
    with caplog.at_level("DEBUG"):
        sent = http.send()
        path, body = {"kill": ("/execution/kill", {}), "cancel": (f"/accounts/{{a}}/orders/{sent['broker_ref']}/cancel", {}),
                      "cancel-all": ("/accounts/{a}/orders/cancel-all", {"typed": "CANCEL ALL"})}.get(
            control, (f"/accounts/{{a}}/orders/{control}", {}))
        done = http.ok("post", path, **body)
    row, = (done["accounts"][0] if control == "kill" else done)["cancelled"]
    raw = str(hidden[0]["orderId"])
    assert deleted(broker) == [raw] and (row["intent"], row["request"], row["ended"]) == (sent["id"], "accepted", True)
    assert http.saved(sent["id"]) == "cancelled"
    with closing(sqlite3.connect(http.db)) as connection:
        assert raw not in "\n".join(connection.iterdump()) and raw not in caplog.text and raw not in str(done)


def test_the_kill_leaves_an_unlisted_exit_and_cancel_all_does_not(http, broker):
    unlisted(broker)
    sent = http.send(STOP)
    assert http.ok("post", "/execution/kill")["accounts"][0]["cancelled"] == [] and deleted(broker) == []
    row, = http.ok("post", "/accounts/{a}/orders/cancel-all", typed="CANCEL ALL")["cancelled"]
    assert row["intent"] == sent["id"] and row["ended"] and len(deleted(broker)) == 1


@pytest.mark.parametrize("later", [False, True])
def test_an_entry_whose_reference_could_not_be_made_is_cancelled_too(http, broker, monkeypatch, later):
    """N3: accepted, but its state is unknown. A kill that was pulled meanwhile, and one that comes later."""
    unlisted(broker)
    make, place, failing = Identities.order_ref, broker.place, []

    def order_ref(self, *args):
        if failing:
            raise IdentityError(failing.pop())
        return make(self, *args)

    def then(body):
        failing.append("The key file is damaged.")
        if not later:
            pull(http)
        return place(body)
    monkeypatch.setattr(Identities, "order_ref", order_ref)
    broker.place = then
    sent = http.send()
    if later:
        assert (sent["state"], sent["broker_ref"]) == ("unknown", None) and deleted(broker) == []
        row, = http.ok("post", "/execution/kill")["accounts"][0]["cancelled"]
        assert (row["intent"], row["request"], row["ended"]) == (sent["id"], "accepted", True)
    assert len(deleted(broker)) == 1 and http.saved(sent["id"]) == "cancelled"


def test_a_cancel_that_came_too_early_is_repeated_once_schwab_lists_the_order(http, broker):
    sent = http.send()
    late, lists = [broker.orders.pop()], []

    def hook(request):
        if broker.latest_order_window(request):
            lists.append(1)
            if len(lists) == 2:
                broker.orders.append(late.pop())
    broker.hook = hook
    broker.cancel = lambda order_id: httpx.Response(404) if late else broker.cancelled(order_id)
    row, = http.ok("post", "/execution/kill")["accounts"][0]["cancelled"]
    assert row["request"] == "accepted" and row["ended"] and len(deleted(broker)) == 2 and http.saved(sent["id"]) == "cancelled"


def test_a_cancel_that_never_shows_up_sends_the_owner_to_schwab(http, broker):
    sent = http.send()
    broker.orders.clear()
    broker.cancel = lambda order_id: httpx.Response(200)
    row, = http.ok("post", "/execution/kill")["accounts"][0]["cancelled"]
    assert (row["intent"], row["request"], row["ended"]) == (sent["id"], "accepted", False)
    assert "Check there that it was cancelled" in row["message"] and len(deleted(broker)) == 1


def test_the_id_of_an_order_is_forgotten_after_a_while(http, broker, clock):
    http.send()
    broker.orders.clear()
    http.orders()
    assert len(live._order_ids) == 1
    clock.advance(live.MATCH_WINDOW.total_seconds() + 1)
    http.orders()                                   # the next read takes it out of memory, not only the next order
    assert live._order_ids == {}
    assert http.ok("post", "/execution/kill")["accounts"][0]["cancelled"][0]["request"] == "not_sent" and deleted(broker) == []


def test_a_kill_cancels_a_new_entry_even_when_the_orders_cannot_be_read(http, broker):
    http.send()
    broker.broken.add(ACCOUNT + "/orders")
    assert "could not be read" in http.ok("post", "/execution/kill")["accounts"][0]["problem"] and len(deleted(broker)) == 1


SHORT = {**stock("AAPL", 0, -1900.0), "shortQuantity": 10}


@pytest.mark.parametrize("holding, side, quantities, roles", [
    (stock("AAPL", 10, 1900.0), "SELL", (10, 10), ["exit", "entry"]), (stock("AAPL", 10, 1900.0), "SELL", (6, 4, 1), ["exit", "exit", "entry"]),
    (stock("AAPL", 10, 1900.0), "SELL", (20, 10), ["entry", "exit"]), (SHORT, "BUY", (10, 10), ["exit", "entry"])])
def test_outside_orders_reduce_a_position_only_together(http, broker, clock, holding, side, quantities, roles):
    """N4"""
    broker.positions, ids = [holding], []
    for quantity in quantities:
        ids.append(broker.rest(order(side, quantity=quantity, price="250.00")))
        clock.advance(1)
    shown = http.orders()["open"]                   # the newest first
    assert [row["role"] for row in reversed(shown)] == roles
    http.ok("post", "/execution/kill")
    assert deleted(broker) == [number for number, role in zip(ids, roles) if role == "entry"]


def test_our_own_exits_and_protective_stops_come_first(http, broker, clock):
    """What the kill switch cancels is the outside order that goes beyond the holding, never the protection."""
    hold(broker, 15)
    late = broker.rest(order("SELL", quantity=5, price="250.00"))
    clock.advance(1)
    stop = broker.rest(order("SELL", quantity=5, kind="STOP", price=None, stop="150"))
    http.send(STOP, quantity=5)
    hold(broker, 10)
    http.ok("post", "/execution/kill")
    assert deleted(broker) == [late] and stop not in deleted(broker)


def test_a_bracket_claims_its_shares_once(http, broker):
    """A stop and a target of which only one can fill: neither adds risk, so the kill leaves both."""
    broker.positions = [stock("AAPL", 10, 1900.0)]
    broker.rest(order("SELL", quantity=10, price="250.00"))
    broker.rest(order("SELL", quantity=10, kind="STOP", price=None, stop="150"))
    broker.orders = [{"orderStrategyType": "OCO", "childOrderStrategies": broker.orders}]
    assert [row["role"] for row in http.orders()["open"]] == ["exit", "exit"]
    http.ok("post", "/execution/kill")
    assert deleted(broker) == []


def test_an_open_order_with_several_legs_makes_exposure_unknown(http, broker):
    """N5: its price says nothing about its risk. Exits do not need the exposure."""
    leg = lambda number, side, name: {"legId": number, "instruction": side, "quantity": 1, "instrument": {
        "assetType": "OPTION", "symbol": schwab.to_schwab_symbol(name), "underlyingSymbol": "SPY"}}
    broker.rest(order("BUY_TO_OPEN", CALL, 1, price="0.50"), orderType="NET_CREDIT", orderLegCollection=[
        leg(1, "BUY_TO_OPEN", "SPY270115P00600000"), leg(2, "SELL_TO_OPEN", "SPY270115P00610000")])
    assert "exposure_known" in failed(http.prepare()) and http.prepare(SELL, quantity=100)["can_confirm"]


def test_exposure_is_counted_under_the_underlying_that_schwab_states(http, broker):
    """N5: an adjusted contract, and an index whose weekly contracts have another root. $36,000 of $40,000 are in use."""
    broker.rest(order("BUY_TO_OPEN", CALL, 72, price="5.00"))
    broker.orders[-1]["orderLegCollection"][0]["instrument"].update(symbol="SPY1  270115C00600000", underlyingSymbol="SPY")
    broker.positions = []
    option = dict(instrument=CALL, limit_price="5.00")
    assert http.prepare(quantity=7, **option)["can_confirm"] and failed(http.prepare(quantity=9, **option)) == {"position_size"}
    held = [Position("SPXW270115C06000000", "option", underlying="$SPX", market_value=Decimal(900))]
    facts = live.Facts(datetime.now(UTC), positions=tuple(held), orders=(), orders_complete=True)
    assert live._stated_underlying(facts, "SPXW") == "$SPX" and live._stated_underlying(facts, "SPY") == "SPY"


@pytest.mark.parametrize("instruction", ["SELL", "SELL_TO_CLOSE"])
def test_an_open_sell_without_a_symbol_leaves_nothing_provably_free(http, broker, instruction):
    """N6: it could sell any holding."""
    broker.rest(order(instruction, quantity=5))
    broker.orders[-1]["orderLegCollection"][0]["instrument"] = {"assetType": "EQUITY", "cusip": "037833100"}
    assert http.orders()["positions"][0]["free_to_sell"] is None
    review = http.prepare(SELL)
    assert failed(review) == {"held"} and "at Schwab" in held_gate(review)
    broker.orders[-1]["orderLegCollection"][0]["instruction"] = "BUY"
    assert http.prepare(SELL)["can_confirm"]


@pytest.mark.parametrize("kind, blocks", [("EQUITY", True), ("OPTION", True), ("ETF", True), ("COLLECTIVE_INVESTMENT", True), (None, True),
                                          ("SOMETHING_NEW", True), ("FIXED_INCOME", False), ("MUTUAL_FUND", False),
                                          ("CASH_EQUIVALENT", False), ("CURRENCY", False)])
@pytest.mark.parametrize("filled", [False, True])
def test_a_sell_without_a_symbol_blocks_only_when_it_can_be_a_stock_or_an_option(http, broker, clock, kind, blocks, filled):
    """L2: a bond that rests at Schwab for weeks says nothing about any stock. What Schwab does not say is taken for one."""
    broker.rest(order("SELL", quantity=5), **(broker.fill(5) if filled else {}))
    broker.orders[-1]["orderLegCollection"][0]["instrument"] = {"cusip": "037833100", **({"assetType": kind} if kind else {})}
    assert http.prepare(SELL)["can_confirm"] is not blocks
    assert free(http) == ("100" if not blocks else "0" if filled else None)


# ------------------------------------------------------------------------------- round 6: credits, clocks, bought-back shares

def sale(ref, quantity, at, side="SELL", filled=None):
    filled = quantity if filled is None else filled
    return outside(ref=ref, side=side, quantity=Decimal(quantity), filled=Decimal(filled), remaining=Decimal(0), entered_at=at,
                   raw_status="FILLED" if filled else "REJECTED", outcome="known", duration="GOOD_TILL_CANCEL",
                   fills=(Fill(Decimal(filled), Decimal(1), at),) if filled else ())


@pytest.fixture
def account(monkeypatch):
    """The accounting alone. ``read(seconds, held, *orders)`` takes in one read at that moment and returns what is free."""
    start, state = datetime(2026, 12, 23, 15, 0, tzinfo=UTC), SimpleNamespace(now=0.0, jumped=0.0, ahead=0)
    at = lambda seconds: start + timedelta(seconds=seconds)
    monkeypatch.setattr(live, "_now", lambda: at(state.now))
    monkeypatch.setattr(live, "monotonic", lambda: state.now - state.jumped, raising=False)
    monkeypatch.setattr(live, "_sales", {})
    monkeypatch.setattr(live, "_looked", {})

    def read(seconds, held, *orders):
        state.now = seconds + 0.3
        facts = live.Facts(at(seconds), positions=position(held), orders=orders, orders_complete=True,
                           ahead=timedelta(seconds=state.ahead))
        live._learn("a", facts, {})
        return live._free_to_sell(facts, "a", "AAPL", [], at(state.now))
    state.read, state.at = read, at
    return state


def test_an_own_sell_that_never_filled_leaves_no_credit(http, broker, clock):
    """R1: 50 left without an order that Schwab lists, while our sell of 30 was not listed. It is rejected, and 20 more are sold."""
    assert free(http) == "100"
    http.send(SELL, quantity=30)
    ours = broker.orders.pop()
    hold(broker, 50)
    clock.advance(3)
    assert free(http) == "20"
    broker.orders.append({**ours, "status": "REJECTED", "remainingQuantity": 0})
    broker.rest(order("SELL", quantity=20, price="190.00"), **broker.fill(20, time=clock.text()))
    assert free(http) == "30"                       # the positions do not show the last 20 yet
    assert failed(http.prepare(SELL, quantity=31)) == {"held"}


@pytest.mark.parametrize("jump", [150, 86400, -150, -86400, live.POSITIONS_LAG.total_seconds() + 1])
@pytest.mark.parametrize("known", [True, False])
def test_a_step_of_the_clock_does_not_end_the_bound(account, jump, known):
    """R2: 100 sold 1 s after a read. The clock is set, or the machine slept, before (or after) the sell was first seen."""
    account.read(0, 100)
    sell = sale("o", 100, account.at(1))
    if known:
        assert account.read(3, 100, sell) == 0
    account.jumped = jump
    begun = 5 + jump
    assert account.read(begun, 100, sell) == 0
    assert account.read(begun + LAG - 10, 100, sell) == 0
    assert account.read(begun + LAG + 1, 100, sell) == 100      # one bound from the step, whichever way it went


@pytest.mark.parametrize("jump", [150, -150])
def test_a_step_of_the_clock_during_a_read(account, jump):
    """The read began by the old clock and is taken in by the new one, and so may an even older one that arrives after it."""
    account.read(0, 100)
    sell = sale("o", 100, account.at(1))
    late = live.Facts(account.at(3), positions=position(100), orders=(sell,), orders_complete=True, ahead=timedelta(0))
    account.now, account.jumped = 3 + jump, jump
    for _ in range(2):
        live._learn("a", late, {})
        assert live._free_to_sell(late, "a", "AAPL", [], account.at(account.now)) == 0


def test_a_step_of_the_clock_keeps_what_was_certain(account):
    """It makes no holding wait that earlier reads had proven, and a clock that is only a little off changes nothing."""
    sell = sale("o", 100, account.at(1))
    account.read(0, 200)
    assert account.read(5, 100, sell) == 100
    account.jumped = 500
    assert account.read(510, 100, sell) == 100
    account.jumped += live.CLOCK_SLACK.total_seconds() - 0.5
    new = sale("p", 50, account.at(511))
    assert account.read(700, 100, sell, new) == 100             # the bound of the new sell is over


def test_small_steps_of_the_clock_add_up(account):
    """Each is within the slack. Together they are most of the bound."""
    account.read(0, 100)
    sell, begun = sale("o", 100, account.at(1)), 1.0
    for _ in range(60):
        account.jumped += 2
        begun += 2.5
        assert account.read(begun, 100, sell) == 0, begun


def test_a_wrong_clock_that_is_corrected_without_a_step(account):
    """Sold 2 s before the second read. Our clock was 100 s ahead of the time Schwab states, and is slowly put right."""
    account.ahead = 100
    assert account.read(0, 100) is None
    sell = sale("o", 100, account.at(-2))
    assert account.read(100, 100, sell) is None
    account.ahead = 0
    assert account.read(130, 100, sell) == 0
    assert account.read(100 + LAG + 1, 100, sell) == 100


def test_a_step_of_the_clock_counts_for_each_account(account):
    sell = sale("o", 100, account.at(1))
    late = lambda: live.Facts(account.at(160), positions=position(100), orders=(sell,), orders_complete=True, ahead=timedelta(0))
    live._learn("b", live.Facts(account.at(0), positions=position(100), orders=(), orders_complete=True, ahead=timedelta(0)), {})
    account.read(0, 100)
    account.jumped = 150
    assert account.read(160, 100, sell) == 0
    live._learn("b", late(), {})
    assert live._free_to_sell(late(), "b", "AAPL", [], account.at(account.now)) == 0


@pytest.mark.parametrize("ahead, ok", [(0, True), (1, True), (-1, True), (None, False), (30, False), (-30, False), (3600, False)])
def test_no_exit_while_our_clock_differs_from_schwabs(http, broker, ahead, ok):
    """R2, C1: the fill times in Schwab's list mean nothing to a clock that is off, and nothing else would tell after a start. An
    answer without a time tells nothing either."""
    broker.ahead = ahead
    review = http.prepare(STOP)
    assert (failed(review) == set()) is ok and free(http) == ("100" if ok else None)
    plan = http.call("post", "/accounts/{a}/liquidate/prepare")
    assert plan.status_code == (200 if ok else 409)
    if not ok:
        for text in (held_gate(review), plan.json()["detail"]):
            wanted = r"clock is \d+ seconds (ahead of|behind) Schwab's" if ahead else "does not say what time it is"
            assert re.search(wanted, text) and "at Schwab" in text, text


def test_a_clock_that_goes_wrong_after_the_review_stops_the_exit(http, broker):
    review = http.prepare(SELL)
    broker.ahead = 30
    assert "clock" in str(http.confirm(review, 409)) and broker.placed() == []
    broker.ahead = 0
    assert http.confirm(review)["state"] == "accepted"


def test_a_clock_error_that_a_slow_answer_hides_does_not_shorten_the_wait(account):
    """C2: our clock is 13 s ahead and no answer shows it. The sale of a moment ago carries a time 13 s before it."""
    sell = sale("o", 100, account.at(-11))
    assert account.read(5, 100, sell) == account.read(121, 100, sell) == 0
    assert account.read(live.POSITIONS_LAG.total_seconds() - 10, 100, sell) == 100


@pytest.mark.parametrize("ahead, lists", [(0, 1), (200, 2), (None, 4)])
def test_a_buy_reads_twice_when_our_clock_cannot_date_a_fill(http, broker, clock, ahead, lists):
    """C3: the fill looks old to a clock that is ahead. Without Schwab's time each read asks for two lists, see ``newest``."""
    broker.accept(order("BUY", "SPY", 1), **broker.fill(1, 600.0, clock.text(400)))
    broker.ahead = ahead
    before = broker.reads.count(ACCOUNT + "/orders")
    http.prepare(BUY)
    assert broker.reads.count(ACCOUNT + "/orders") - before == lists


@pytest.mark.parametrize("listed", ["late", "regressing"])
def test_a_buy_that_the_order_list_does_not_have_yet_is_not_counted_twice(account, listed):
    """Item 3: why a listed buy does not count. The positions show 200 with the buy of 100, the order list has it later, and all
    200 are sold meanwhile. Adding the buy to what was certain would free 100 of 0."""
    buy, sell = sale("b", 100, account.at(1), side="BUY"), sale("o", 200, account.at(6))
    assert account.read(0, 100) == 100
    if listed == "regressing":
        assert account.read(3, 200, buy) == 200
    earlier = [sale("b", 100, account.at(1), side="BUY", filled=60)] if listed == "regressing" else []
    assert account.read(5, 200, *earlier) == 200
    assert account.read(8, 200, buy, sell) == 0


# ------------------------------------------------------------------------------- a database that is older than the last live order

def note_of(http):
    return http.db.with_name(f"{http.db.stem}.live-ledger.json")


def noted(http):
    return json.loads(note_of(http).read_text(encoding="utf-8"))


def copy_of(http, name="backup"):
    """The database as it is now, as a backup makes it."""
    target = http.db.with_name(name)
    with closing(sqlite3.connect(http.db)) as source, closing(sqlite3.connect(target)) as saved:
        source.backup(saved)
    return target


def put_back(http, saved):
    with closing(sqlite3.connect(saved)) as source, closing(sqlite3.connect(http.db)) as target:
        source.backup(target)
    live._ready.clear()
    live.recover(http.db)


def switch(http):
    return rows(http.db, "SELECT killed, kill_reason FROM live_execution_state WHERE scope='global'")[0]


CHECK = "Check positions, orders and stops at Schwab, then release."


def test_the_newest_order_is_noted_before_its_request(http, broker):
    seen, place = [], broker.place
    broker.place = lambda body: seen.append(noted(http)) or place(body)
    first, second = http.send(), http.send(SELL, quantity=1)
    assert [row["intent"] for row in seen] == [first["id"], second["id"]] and set(seen[0]) == {"intent", "at", "killed"}
    assert seen[1]["at"] >= second["dispatched_at"] and seen[1]["killed"] is False
    assert note_of(http).stat().st_mode & 0o777 == 0o600


def test_without_the_note_nothing_is_bought_and_selling_goes_on(http, broker, monkeypatch):
    def broken(*_):
        raise OSError("read-only")
    monkeypatch.setattr(schwab, "write_token_file", broken)
    sent = http.send()
    assert sent["state"] == "rejected" and "could not note this order" in sent["events"][-1]["reason"] and broker.placed() == []
    assert http.send(SELL)["state"] == "accepted" and len(broker.placed()) == 1
    assert http.ok("post", "/execution/kill")["killed"] and not http.ok("post", "/execution/rearm", typed="re-arm")["kill"]["on"]


@pytest.mark.parametrize("prepared", [False, True])
def test_a_database_without_the_last_live_order_starts_with_the_kill_switch(http, broker, prepared):
    """Also when the copy was made while the order waited for its confirmation."""
    http.send(quantity=1)
    review = http.prepare()
    saved = copy_of(http) if prepared else None
    if not prepared:
        http.ok("post", f"/orders/{review['intent']}/discard")
        saved, review = copy_of(http), http.prepare()
    sent = http.confirm(review)
    put_back(http, saved)
    assert switch(http) == (1, f"The database is older than the last live order. {CHECK}")
    status = http.ok("get", "/execution")
    assert status["kill"]["on"] and status["kill"]["note"].endswith(CHECK) and "kill" in {row["id"] for row in http.prepare()["locks"]}
    assert noted(http)["intent"] == sent["id"]
    http.ok("post", "/execution/rearm", typed="re-arm")
    assert noted(http)["intent"] != sent["id"] and noted(http)["killed"] is False
    live.recover(http.db)
    assert switch(http) == (0, None)


def test_a_database_without_the_last_kill_starts_with_it(http):
    http.send()
    saved = copy_of(http)
    http.ok("post", "/execution/kill")
    assert noted(http)["killed"] is True
    put_back(http, saved)
    assert switch(http) == (1, f"The database does not have the last kill. {CHECK}")


def test_restoring_kill_new_risk_does_not_remove_a_later_halt_all(http):
    http.ok("post", "/execution/kill", mode="kill_new_risk")
    saved = copy_of(http)
    http.ok("post", "/execution/kill", mode="halt_all")
    assert noted(http)["kill_mode"] == "halt_all"
    put_back(http, saved)
    assert http.ok("get", "/execution")["kill"]["mode"] == "halt_all"


def test_a_copy_that_has_the_last_order_starts_as_it_was(http):
    http.send()
    put_back(http, copy_of(http))
    assert switch(http) == (0, None)


def test_nothing_happens_without_a_file_or_an_order(linked):
    live.recover(linked.db)
    assert switch(linked) == (0, None) and not note_of(linked).exists()


def test_each_database_of_a_folder_has_a_note_of_its_own(http):
    """R1: the note of another database neither kills this one nor hides that an older copy of it was put back."""
    http.send()
    saved = copy_of(http)
    sent = http.send()
    other = http.db.with_name("other.sqlite3")
    initialize_database(other)
    live.recover(other)
    with closing(sqlite3.connect(other)) as c:
        assert c.execute("SELECT killed FROM live_execution_state WHERE scope='global'").fetchone() == (0,)
    assert live._note_ledger(other) and noted(http)["intent"] == sent["id"]
    put_back(http, saved)
    assert switch(http) == (1, f"The database is older than the last live order. {CHECK}")


def test_a_note_that_cannot_be_read_counts_as_a_kill(http):
    http.send()
    note_of(http).write_text("{", encoding="utf-8")
    live.recover(http.db)
    assert switch(http) == (1, f"The note of the last live order cannot be read. {CHECK}")


def test_a_crash_before_the_note_of_a_kill_or_a_release_ends_killed(http, monkeypatch):
    http.send()
    with monkeypatch.context() as patch:
        patch.setattr(live, "_note_ledger", lambda path: False)
        http.ok("post", "/execution/kill", reason="Mine")
    live.recover(http.db)
    assert switch(http) == (1, "Mine")
    http.ok("post", "/execution/kill")
    with monkeypatch.context() as patch:
        patch.setattr(live, "_note_ledger", lambda path: False)
        http.ok("post", "/execution/rearm", typed="re-arm")
    live.recover(http.db)
    assert switch(http)[0] == 1
