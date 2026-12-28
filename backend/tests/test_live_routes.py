"""LIVE routes (Prompt 87 C-be): access, environment guard, manual accounts, imports, brokerage connections, Schwab sign-in."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json
import sqlite3
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx2 as httpx
import pytest

from backend import auth, live_accounts, live_routes, main, schwab, schwab_callback
from backend.brokers import service as broker_service
from backend.brokers.base import Balances, BrokerAccount, BrokerError, Capabilities, ConnectionState as State, Page
from backend.brokers.identity import Identities, mask
from backend.observations import record_observation
from backend.workspace import DEFAULT_PROFILE_ID

LIVE = {"X-Bullward-Environment": "live"}
AS_OF = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)
HEAD = "Symbol,Quantity,Price,Cost Basis\n"
CALL = "SPY270115C00600000"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return AS_OF.astimezone(tz)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(live_accounts, "datetime", Clock)


class Broker:
    """A mocked login with three accounts."""
    order_days = 7

    def __init__(self, ids, provider, numbers=("11112222", "33334444", "55556666")):
        self.ids, self.provider, self.numbers = ids, provider, numbers
        self.types = dict.fromkeys(numbers, "unknown")
        self.read, self.listed, self.equity, self.closed, self.fail = [], 0, D("1234.567"), False, None

    def fingerprints(self):
        return self.ids.remember(self.provider, [dict(id=n, number=n, hash=None) for n in self.numbers])

    async def accounts(self):
        self.listed += 1
        if self.fail:
            raise self.fail
        return tuple(BrokerAccount(self.provider, f, mask(n), self.types[n])
                     for f, n in zip(self.fingerprints(), self.numbers))

    def describe(self, account):
        return account

    async def balances(self, fingerprint):
        self.read.append(fingerprint)
        return Balances(as_of=AS_OF, equity=self.equity, cash=D(5))

    async def positions(self, fingerprint):
        return Page(())

    async def orders(self, fingerprint, since, until):
        return Page(())

    def capabilities(self, fingerprint):
        settled = self.ids.resolve(self.provider, fingerprint)["number"] == self.numbers[1]
        return Capabilities(fills="executions", settled_cash=settled, positions_day_pnl=True)

    def login_stamp(self):
        return 1

    def drop_cached(self):
        pass

    async def aclose(self):
        self.closed = True


@pytest.fixture
def db(temp_db, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=temp_db), raising=False)
    auth._failures.clear()
    live_accounts._previews.clear()
    return temp_db


def client(token=None, headers=LIVE):
    return TestClient(main.app, base_url="http://127.0.0.1:8001", headers=headers,
                      cookies={auth.COOKIE_NAME: token} if token else None)


def sign_up(db, login):
    owner = auth.create_account(db, auth.SignUp(display_name="Owner", login=login, password="Rudder!Lake7"))["id"]
    return owner, auth.create_session(db, owner)[0]


@pytest.fixture
def http(db):
    return client(sign_up(db, "owner@example.test")[1])


@pytest.fixture
def other(db):
    return client(sign_up(db, "other@example.test")[1])


@pytest.fixture
def brokers(tmp_path):
    ids = Identities(tmp_path / "fingerprint.key")
    adapters = {name: Broker(ids, name) for name in ("schwab", "webull")}
    broker_service.set_service(broker_service.BrokerService(list(adapters.values()), ids))
    return adapters


def rows(db, sql, *args):
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(sql, args).fetchall()


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def manual(http, name="Fidelity", **body):
    return ok(http.post("/api/live/accounts", json={"name": name, **body}), 201)["id"]


def hold(http, key, instrument="AAPL", quantity="10", cost="900"):
    return http.post(f"/api/live/accounts/{key}/holdings", json=dict(instrument=instrument, quantity=quantity, cost_basis=cost))


class Tokens:
    """Schwab's token endpoint: the tokens name the code they were issued for."""
    during = None

    def __init__(self):
        self.codes = []

    def __call__(self, request):
        form = parse_qs(request.content.decode())
        if self.during:
            hook, self.during = self.during, None
            hook()
        code = (form.get("code") or ["refreshed-" + form.get("refresh_token", ["?"])[0]])[0]
        self.codes.append(code)
        return httpx.Response(200, json=dict(access_token=f"access-{code}", refresh_token=f"refresh-{code}", expires_in=1800))


@pytest.fixture(autouse=True)
def oauth(tmp_path, monkeypatch):
    """The real Schwab client over a mocked token endpoint. The listener is recorded, not started."""
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "client-id-fixture")
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "client-secret-fixture")
    monkeypatch.setenv("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")
    monkeypatch.setenv("WEBULL_LIVE_READ_ENABLED", "")
    tokens, listeners, path = Tokens(), [], tmp_path / "schwab-token.json"
    reader = schwab.SchwabClient(path=path, transport=httpx.MockTransport(tokens))
    schwab.set_client(reader)
    monkeypatch.setattr(schwab_callback, "start", lambda listener, callback: listeners.append(listener))
    return SimpleNamespace(tokens=tokens, listeners=listeners, client=reader,
                           saved=lambda: json.loads(path.read_text())["refresh_token"] if path.exists() else None)


def paper(http):
    return client(http.cookies[auth.COOKIE_NAME], {})


def begin(http):
    """Open the Schwab sign-in page; returns its OAuth state."""
    opened = paper(http).get("/api/schwab/login", follow_redirects=False)
    assert opened.status_code == 307, opened.text
    return parse_qs(urlsplit(opened.headers["location"]).query)["state"][0]


def redirect(state, code="one"):
    return f"https://127.0.0.1:8182/?code={code}" + (f"&state={state}" if state else "")


def finish(http, state, code="one"):
    return paper(http).post("/api/schwab/authorize", json={"redirect_url": redirect(state, code)})


def sign_in_schwab(http, code="one"):
    ok(finish(http, begin(http), code))


def link(http, provider="schwab", count=1, account_class=None):
    if provider == "schwab" and not next(p for p in ok(http.get("/api/live/accounts"))["providers"] if p["provider"] == provider)["owned"]:
        sign_in_schwab(http)
    found = ok(http.post(f"/api/live/brokers/{provider}/connect"))["accounts"]
    return ok(claim(http, provider, *(account["fingerprint"] for account in found[:count]), account_class=account_class),
              201)["accounts"]


def claim(http, provider, *fingerprints, account_class=None):
    chosen = [dict(fingerprint=f, **({"account_class": account_class} if account_class else {})) for f in fingerprints]
    return http.post(f"/api/live/brokers/{provider}/accounts", json={"accounts": chosen})


# ------------------------------------------------------------------------------- access

def served(part):
    """(method, path template) of every mounted route whose path contains ``part``."""
    return [(method.upper(), path) for path, methods in main.app.openapi()["paths"].items() if part in path
            for method in methods]


RUN = "la_" + "a" * 32


def live_requests(account="lv_" + "a" * 32):
    """Every mounted LIVE route, with valid path values and, where it takes one, a valid body."""
    bodies = {"/accounts": {"name": "x"}, "/cash": {"amount": "1"}, "/holdings": {"instrument": "AAPL", "quantity": "1"},
              "/holdings/AAPL": {"quantity": "1"}, "/import/preview": {"mode": "update", "data": HEAD + "AAPL,1,1,1\n"},
              "/import/apply": {"preview_id": "x"}, f"/accounts/{account}": {"name": "x"},
              "/schwab/accounts": {"accounts": [{"fingerprint": "a" * 64}]}, "/class": {"account_class": "taxable"},
              "/release": {"confirm": True}, "/liquidate/confirm": {"batch": "a" * 32},
              "/orders/prepare": dict(side="buy", instrument="AAPL", quantity=1, limit_price="1"),
              "/modify/prepare": dict(quantity=1, order_type="limit", limit_price="1"),
              "/execution/limits": dict(max_order_notional="1", max_market_notional="1", max_position_pct="1",
                                        max_open_orders=1, daily_loss_pct="1"),
              "/execution/kill": {}, "/execution/rearm": {}, "/execution/activate": {}, "/orders/cancel-all": {},
              f"/orders/{'a' * 32}/confirm": {"consent": "a" * 64}, f"/orders/{'a' * 32}/resolve": {"resolution": "not_placed"},
              "/automation/preview": {"account": account, "tickers": [{"symbol": "SPY"}]},
              "/automation/runs": {"account": account, "tickers": [{"symbol": "SPY"}]},
              f"/runs/{RUN}": {"tickers": [{"symbol": "SPY"}]}, f"/runs/{RUN}/arm": {"settings_hash": "a" * 64}, "/settle": {},
              "/analyze/holdings": {"account": account}}
    found = []
    for method, template in served("/api/live"):
        path = template.format(account=account, instrument="AAPL", provider="schwab", fingerprint="a" * 64,
                               intent="a" * 32, ref="a" * 64, run=RUN, lot="ll_" + "a" * 32)
        body = next((body for end, body in sorted(bodies.items(), key=lambda b: -len(b[0])) if path.endswith(end)), None)
        found.append((method, path, body))
    return found


def test_every_live_route_is_covered_by_the_access_tests():
    requests = live_requests()
    assert len(requests) >= 42
    assert {path.split("/")[3] for _, path, _ in requests} == {"accounts", "analyze", "automation", "brokers", "compare",
                                                                 "execution", "orders"}


def test_every_live_route_refuses_no_session_and_a_passwordless_profile(db, brokers):
    passwordless = auth.create_session(db, DEFAULT_PROFILE_ID)[0]
    for token in (None, "not-a-session", passwordless):
        http = client(token)
        for method, path, body in live_requests():
            assert http.request(method, path, json=body).status_code == 401, (method, path)
    assert rows(db, "SELECT count(*) FROM live_accounts") == [(0,)]
    assert not brokers["schwab"].listed


def test_every_account_route_hides_another_profiles_account(db, http, other, brokers):
    key = manual(http, cash="5")
    ok(hold(http, key), 201)
    before = rows(db, "SELECT * FROM live_accounts"), rows(db, "SELECT * FROM manual_holdings")
    for method, path, body in live_requests(key):
        if key in path:
            assert other.request(method, path, json=body).status_code == 404, (method, path)
    assert (rows(db, "SELECT * FROM live_accounts"), rows(db, "SELECT * FROM manual_holdings")) == before
    assert ok(other.get("/api/live/accounts"))["accounts"] == []


@pytest.mark.parametrize("paper", ["live", DEFAULT_PROFILE_ID, "lv_123", "LV_" + "a" * 32])
def test_account_routes_do_not_take_a_paper_id(http, paper):
    for method, path, body in live_requests(paper):
        if f"/accounts/{paper}" in path:
            assert http.request(method, path, json=body).status_code == 422, (method, path)


def test_paper_routes_do_not_take_a_live_id(db, http):
    key, caller = manual(http), paper(http)
    owner = rows(db, "SELECT profile FROM live_accounts")[0][0]
    templates = served("{book}")
    assert len(templates) >= 11
    for method, template in templates:
        path = template.format(book=key, profile=owner, profile_id=owner)
        assert caller.request(method, path, json={}).status_code == 422, (method, path)
    ticket = dict(book=key, code="AAPL", option=False, side="BUY", quantity=1, limit="1", request_id=str(uuid4()))
    order = dict(book=key, action="buy", quantity=1, symbol="AAPL", request_id=str(uuid4()))
    for path, body in (("/api/paper/tickets", ticket), ("/api/paper/orders", order),
                       ("/api/paper/orders/1/cancel", dict(book=key)),
                       (f"/api/profiles/{owner}/watchlists", dict(name="x", symbols=["AAPL"], tag=key))):
        assert caller.post(path, json=body).status_code == 422, path
    assert caller.get("/api/paper", params={"book": key}).status_code == 422


def test_a_watchlist_can_still_be_tagged_with_a_paper_portfolio(db, http):
    owner = rows(db, "SELECT profile_id FROM profile_credentials")[0][0]
    book = rows(db, "SELECT id FROM paper_portfolios WHERE profile_id=?", owner)[0][0]
    for tag in (book, None):
        ok(paper(http).post(f"/api/profiles/{owner}/watchlists", json=dict(name="x", symbols=["AAPL"], tag=tag)))
    assert sorted(row["tag"] or "" for row in ok(paper(http).get(f"/api/profiles/{owner}/watchlists"))) == ["", book]


# ------------------------------------------------------------------------------- environments

@pytest.mark.parametrize("header,live,paper", [
    (None, 409, 200), ("paper", 409, 200), ("live", 200, 409), ("LIVE", 200, 409), ("other", 409, 409),
    ("live, paper", 409, 409), ("", 409, 409)])
def test_the_header_must_fit_the_path(http, header, live, paper):
    token = http.cookies[auth.COOKIE_NAME]
    caller = client(token, {} if header is None else {"X-Bullward-Environment": header})
    assert caller.get("/api/live/accounts").status_code == live
    assert caller.get("/api/health").status_code == paper


def test_two_different_headers_are_refused(http):
    both = [("X-Bullward-Environment", "live"), ("X-Bullward-Environment", "paper")]
    for path in ("/api/live/accounts", "/api/health"):
        assert client(http.cookies[auth.COOKIE_NAME], {}).get(path, headers=both).status_code == 409


def test_a_live_request_never_reaches_a_paper_handler(db, http):
    before = rows(db, "SELECT count(*) FROM paper_orders")
    order = dict(book="live", action="buy", quantity=1, symbol="AAPL", request_id=str(uuid4()))
    assert http.post("/api/paper/orders", json=order).status_code == 409
    assert http.get("/api/liveness").status_code == 409             # not under /api/live/
    assert rows(db, "SELECT count(*) FROM paper_orders") == before


def test_a_live_websocket_outside_live_is_closed():
    sent = []

    async def run():
        async def served(*_):
            sent.append("served")

        async def send(message):
            sent.append(message)
        guard = live_routes.EnvironmentGuard(served)
        socket = dict(type="websocket", path="/api/candles/live", headers=[(b"x-bullward-environment", b"live")])
        await guard(socket, None, send)
        await guard({**socket, "headers": []}, None, send)
        await guard(dict(type="lifespan"), None, send)
    asyncio.run(run())
    assert sent == [{"type": "websocket.close", "code": 1008}, "served", "served"]


def test_a_foreign_page_is_refused(http):
    assert http.get("/api/live/accounts", headers={"Origin": "https://example.test"}).status_code == 403


# ------------------------------------------------------------------------------- manual accounts

def test_create_rename_cash_and_archive(db, http):
    key = manual(http, "  Fidelity  ", account_type="ira")
    account, = ok(http.get("/api/live/accounts"))["accounts"]
    assert (account["name"], account["kind"], account["execution"], account["cash"]) == ("Fidelity", "manual", "none", None)
    assert ok(http.patch(f"/api/live/accounts/{key}", json={"name": "Old 401k"}))["name"] == "Old 401k"
    cash = ok(http.put(f"/api/live/accounts/{key}/cash", json={"amount": "1500.50"}))
    assert cash["cash"] == "1500.50" and cash["cash_at"]
    for bad in ("-1", "1.234", "NaN", "10000000000000"):
        assert http.put(f"/api/live/accounts/{key}/cash", json={"amount": bad}).status_code == 422
    ok(hold(http, key), 201)
    assert ok(http.post(f"/api/live/accounts/{key}/archive"))["status"] == "archived"
    assert ok(http.get(f"/api/live/accounts/{key}/holdings"))["holdings"][0]["instrument"] == "AAPL"     # stays viewable
    for method, path, body in live_requests(key):
        if key in path and method != "GET" and not path.endswith("/apply"):
            assert http.request(method, path, json=body).status_code == 409, (method, path)
    assert rows(db, "SELECT count(*) FROM manual_holdings") == [(1,)]


def test_holdings_use_one_canonical_key(db, http):
    key = manual(http)
    ok(hold(http, key, "aapl", "1.50000000", None), 201)
    assert hold(http, key, " AAPL ").status_code == 409
    option = ok(hold(http, key, "SPY   270115C00600000", "2", "1000"), 201)["holdings"][1]
    assert {name: option[name] for name in ("instrument", "underlying", "expiry", "strike", "option_type", "multiplier")} == dict(
        instrument=CALL, underlying="SPY", expiry="2027-01-15", strike="600", option_type="CALL", multiplier=100)
    assert hold(http, key, CALL).status_code == 409
    edited = ok(http.put(f"/api/live/accounts/{key}/holdings/SPY   270115C00600000", json={"quantity": "3"}))
    assert [(h["instrument"], h["quantity"], h["cost_basis"]) for h in edited["holdings"]] == [
        ("AAPL", "1.5", None), (CALL, "3", None)]
    assert http.put(f"/api/live/accounts/{key}/holdings/MSFT", json={"quantity": "3"}).status_code == 404
    left = ok(http.delete(f"/api/live/accounts/{key}/holdings/aapl"))
    assert [h["instrument"] for h in left["holdings"]] == [CALL]
    assert http.delete(f"/api/live/accounts/{key}/holdings/AAPL").status_code == 404


@pytest.mark.parametrize("instrument", ["", "123", "A B", "F279915C00012000", "SPY270115C00000000", "../x", "SPY270115X00600000"])
def test_unknown_instruments_are_refused(http, instrument):
    assert hold(http, manual(http), instrument).status_code == 422


@pytest.mark.parametrize("quantity,cost", [("0", "1"), ("-1", "1"), ("1.123456789", "1"), ("1", "-1"), ("NaN", "1"),
                                           ("Infinity", "1"), ("10000000000000", "1")])
def test_holding_amounts_are_bounded(http, quantity, cost):
    assert hold(http, manual(http), "AAPL", quantity, cost).status_code == 422


def test_manual_routes_refuse_a_brokerage_account(http, brokers):
    key = link(http)[0]["id"]
    for_brokers = ("valuations", "execution", "orders", "reconcile", "liquidate")      # orders: test_live_execution
    for method, path, body in live_requests(key):
        if key in path and path.partition(key)[2].strip("/").split("/")[0] not in for_brokers + ("class",):
            assert http.request(method, path, json=body).status_code == 409, (method, path)


# ------------------------------------------------------------------------------- valuations

def test_valuations_come_from_stored_marks_one_row_per_trading_date(db, http):
    now = AS_OF
    record_observation(db, {"id": "AAPL", "time": int(now.timestamp() * 1000) - 60_000, "price": 100}, now)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("INSERT INTO option_marks VALUES (?, '2026-12-22', '2026-12-22T20:00:00+00:00', '5.25')", (CALL,))
    key = manual(http, cash="50")
    ok(hold(http, key, "AAPL", "1.5", "10"), 201)
    body = ok(hold(http, key, CALL, "2", "700"), 201)
    assert [(h["price"], h["value"], h["source"]) for h in body["holdings"]] == [("100", "150.00", "mark"), ("5.25", "1050.00", "mark")]
    assert (body["total"]["equity"], body["total"]["source"]) == ("1250.00", "marks")
    assert body["total"]["as_of"] == "2026-12-22T20:00:00.000000+00:00"     # as old as its oldest price
    ok(hold(http, key, "ZZZZ", "3", "30"), 201)                             # no stored price: counted at cost
    ok(hold(http, key, "YYYY", "3", None), 201)                             # neither: not counted
    ok(hold(http, key, "SPY200117C00100000", "1", "400"), 201)              # expired: its outcome is not known
    seen = ok(http.get(f"/api/live/accounts/{key}/holdings"))
    assert {h["instrument"]: h["source"] for h in seen["holdings"]} == {
        "AAPL": "mark", CALL: "mark", "ZZZZ": "cost", "YYYY": "unpriced", "SPY200117C00100000": "expired"}
    saved, = ok(http.get(f"/api/live/accounts/{key}/valuations"))["valuations"]
    assert (saved["equity"], saved["cash"], saved["positions_value"], saved["source"]) == ("1280.00", "50.00", "1230.00", "partial")


def test_an_account_without_any_figure_has_no_valuation(db, http):
    key = manual(http)
    assert ok(http.get(f"/api/live/accounts/{key}/holdings"))["total"] is None
    ok(hold(http, key, "YYYY", "3", None), 201)
    assert ok(http.get(f"/api/live/accounts/{key}/valuations"))["valuations"] == []


def test_a_total_without_the_cash_is_partial(db, http):
    record_observation(db, {"id": "AAPL", "time": int(AS_OF.timestamp() * 1000) - 60_000, "price": 100}, AS_OF)
    key = manual(http)
    total = ok(hold(http, key, "AAPL", "1", "10"), 201)["total"]
    assert (total["equity"], total["cash"], total["source"]) == ("100.00", None, "partial")


def option_mark(db, code, seen, mark):
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("INSERT OR REPLACE INTO option_marks VALUES (?, ?, ?, ?)", (code, seen[:10], seen, mark))


def test_the_oldest_price_is_found_across_time_zones(db, http):
    put = "SPY270115P00600000"
    option_mark(db, CALL, "2026-12-22T10:00:00-05:00", "5")
    option_mark(db, put, "2026-12-22T14:00:00+00:00", "0.0000001")
    key = manual(http)
    ok(hold(http, key, CALL), 201)
    body = ok(hold(http, key, put), 201)
    assert [(h["price"], h["price_at"]) for h in body["holdings"]] == [
        ("5", "2026-12-22T15:00:00.000000+00:00"), ("0.0000001", "2026-12-22T14:00:00.000000+00:00")]
    assert body["total"]["as_of"] == "2026-12-22T14:00:00.000000+00:00"


@pytest.mark.parametrize("mark,quantity", [("1e14", "1000000000000"), ("2000", "1000000000000"), ("1e40", "1"),
                                           ("NaN", "5"), ("junk", "5"), ("-3", "5")])
def test_no_holding_can_break_reading_its_account(db, http, mark, quantity):
    option_mark(db, CALL, "2026-12-22T20:00:00+00:00", mark)
    key = manual(http, cash="5")
    ok(hold(http, key, CALL, quantity, None), 201)
    body = ok(http.get(f"/api/live/accounts/{key}/holdings"))
    assert body["holdings"][0]["value"] is None and body["holdings"][0]["source"] == "unpriced"
    assert (body["total"]["equity"], body["total"]["source"]) == ("5.00", "partial")
    assert len(ok(http.get(f"/api/live/accounts/{key}/valuations"))["valuations"]) == 1


def test_many_large_holdings_leave_the_account_readable(db, http):
    key = manual(http)
    for index in range(12):
        code = f"SPY270115C00{index + 100:03}000"
        option_mark(db, code, "2026-12-22T20:00:00+00:00", "9")
        ok(hold(http, key, code, "1000000000000"), 201)
    assert ok(http.get(f"/api/live/accounts/{key}/holdings"))["total"] is None      # 1.08e16 is no believable total
    ok(http.get(f"/api/live/accounts/{key}/valuations"))


def test_reading_an_unchanged_account_never_writes_while_time_passes(db, http, monkeypatch):
    class Advancing(datetime):
        ticks = 0

        @classmethod
        def now(cls, tz=None):
            cls.ticks += 1
            return (AS_OF + timedelta(seconds=cls.ticks)).astimezone(tz)
    monkeypatch.setattr(live_accounts, "datetime", Advancing)
    key = manual(http, cash="50")
    ok(hold(http, key, "ZZZZ", "3", "30"), 201)
    first = ok(http.get(f"/api/live/accounts/{key}/valuations"))
    monkeypatch.setattr(live_accounts, "transaction", lambda *_: pytest.fail("took the write lock"))
    for _ in range(3):
        ok(http.get(f"/api/live/accounts/{key}/holdings"))
        assert ok(http.get(f"/api/live/accounts/{key}/valuations")) == first


def test_removing_the_last_known_value_clears_todays_total_only(db, http):
    key = manual(http)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("""INSERT INTO manual_valuations (account, kind, day, equity, source, as_of)
                              VALUES (?, 'manual', '2026-12-22', '7.00', 'marks', 'x')""", (key,))
    for clear in (lambda: http.delete(f"/api/live/accounts/{key}/holdings/ZZZZ"),
                  lambda: http.put(f"/api/live/accounts/{key}/holdings/ZZZZ", json={"quantity": "3"})):
        ok(hold(http, key, "ZZZZ", "3", "900"), 201)
        assert [v["day"] for v in ok(http.get(f"/api/live/accounts/{key}/valuations"))["valuations"]] == ["2026-12-22", "2026-12-23"]
        assert ok(clear())["total"] is None
        assert [v["day"] for v in ok(http.get(f"/api/live/accounts/{key}/valuations"))["valuations"]] == ["2026-12-22"]


def test_a_weekend_window_counts_from_the_trading_date(db, http, monkeypatch):
    class Sunday(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 17, 0, tzinfo=UTC).astimezone(tz)
    monkeypatch.setattr(live_accounts, "datetime", Sunday)
    key = manual(http, cash="100")
    shown = ok(http.get(f"/api/live/accounts/{key}/valuations", params={"days": 1}))["valuations"]
    assert [(row["day"], row["equity"]) for row in shown] == [("2026-12-18", "100.00")]


def test_cash_reads_the_same_everywhere(http):
    key = manual(http, cash="1500.5")
    body = ok(http.get(f"/api/live/accounts/{key}/holdings"))
    assert body["account"]["cash"] == body["total"]["cash"] == "1500.50"
    assert ok(http.put(f"/api/live/accounts/{key}/cash", json={"amount": "100"}))["cash"] == "100.00"


def test_an_unchanged_or_archived_account_is_not_written_again(db, http, monkeypatch):
    key = manual(http, cash="50")
    ok(hold(http, key, "ZZZZ", "3", "30"), 201)
    monkeypatch.setattr(live_accounts, "_save_total", lambda *_: pytest.fail("written"))
    ok(http.get(f"/api/live/accounts/{key}/valuations"))
    ok(http.post(f"/api/live/accounts/{key}/archive"))
    monkeypatch.setattr(live_accounts, "_day", lambda moment: "2026-12-24")
    assert len(ok(http.get(f"/api/live/accounts/{key}/valuations"))["valuations"]) == 1


# ------------------------------------------------------------------------------- manual imports

def preview(http, key, mode, data):
    return http.post(f"/api/live/accounts/{key}/import/preview", json=dict(mode=mode, data=HEAD + data))


def apply(http, key, shown, confirm=None):
    return http.post(f"/api/live/accounts/{key}/import/apply", json=dict(preview_id=shown["preview_id"], confirm=confirm))


def held(db):
    return {row[0]: row[1:] for row in rows(db, "SELECT instrument, quantity, cost_basis FROM manual_holdings")}


def test_replace_needs_the_name_and_keeps_options(db, http):
    key = manual(http)
    for instrument in ("AAPL", "MSFT", CALL):
        ok(hold(http, key, instrument), 201)
    before = [rows(db, f"SELECT count(*) FROM {table}") for table in ("import_batches", "portfolio_adjustments", "paper_orders")]
    shown = ok(preview(http, key, "replace", "AAPL,2.5,100,200\nNVDA,1,100,90\nCASH,,,\n".replace("CASH,,,\n", "")))
    assert {name: [item["symbol"] for item in items] for name, items in shown["rows"].items()} == dict(
        added=["NVDA"], modified=["AAPL"], removed=["MSFT"], unchanged=[], rejected=[])
    assert shown["rows"]["modified"][0]["before"] == dict(shares="10", basis="900")
    assert shown["rows"]["modified"][0]["after"] == dict(shares="2.5", basis="200")
    assert shown["can_apply"] and any("Option contracts" in text for text in shown["warnings"])
    assert len(held(db)) == 3
    for wrong in (None, "fidelity", ""):
        assert apply(http, key, shown, wrong).status_code == 422
    done = ok(apply(http, key, shown, "Fidelity"))
    assert done["totals"] == dict(added=1, modified=1, removed=1, unchanged=0, rejected=0)
    assert held(db) == {"AAPL": ("2.5", "200"), "NVDA": ("1", "90"), CALL: ("10", "900")}
    assert rows(db, "SELECT id, account, mode, added, modified, removed FROM manual_imports") == [
        (done["batch_id"], key, "replace", 1, 1, 1)]
    assert rows(db, "SELECT count(*) FROM manual_valuations") == [(1,)]
    assert before == [rows(db, f"SELECT count(*) FROM {table}")
                      for table in ("import_batches", "portfolio_adjustments", "paper_orders")]
    assert apply(http, key, shown, "Fidelity").status_code == 409           # used once


def test_update_and_append_change_only_what_they_name(db, http):
    key = manual(http)
    for instrument in ("AAPL", "MSFT"):
        ok(hold(http, key, instrument), 201)
    ok(apply(http, key, ok(preview(http, key, "update", "AAPL,4,100,400\nNVDA,1,100,90\n"))))
    assert held(db) == {"AAPL": ("4", "400"), "MSFT": ("10", "900"), "NVDA": ("1", "90")}
    shown = ok(preview(http, key, "append", "AAPL,9,100,1\nAMD,2,100,50\n"))
    assert "Already held" in shown["rows"]["rejected"][0]["reason"]
    ok(apply(http, key, shown))
    assert held(db)["AAPL"] == ("4", "400") and held(db)["AMD"] == ("2", "50")


def test_a_file_without_costs_keeps_a_known_cost_and_warns_about_new_ones(db, http):
    key = manual(http)
    ok(hold(http, key), 201)
    shown = ok(http.post(f"/api/live/accounts/{key}/import/preview",
                         json=dict(mode="update", data="Symbol,Quantity\nAAPL,10\nMSFT,1\n")))
    assert [item["symbol"] for item in shown["rows"]["unchanged"]] == ["AAPL"]
    assert any("no cost for MSFT" in text for text in shown["warnings"])
    ok(apply(http, key, shown))
    assert held(db) == {"AAPL": ("10", "900"), "MSFT": ("1", None)}


def test_invalid_rows_block_a_replacement_but_not_an_update(db, http):
    key = manual(http)
    data = "AAPL,0,100,1\nF270115C00012000,1,1,1\nMSFT,1,100,90\nMSFT,2,100,90\nNVDA,1,100,90\n"
    shown = ok(preview(http, key, "replace", data))
    assert not shown["can_apply"] and "row 2, 3, 4, 5" in shown["blockers"][0]
    assert apply(http, key, shown, "Fidelity").status_code == 409 and held(db) == {}
    ok(apply(http, key, ok(preview(http, key, "update", data))))
    assert held(db) == {"NVDA": ("1", "90")}
    assert http.post(f"/api/live/accounts/{key}/import/preview", json=dict(mode="update", data="nothing")).status_code == 422


def test_a_stale_foreign_or_expired_preview_is_409(db, http, monkeypatch):
    key, second = manual(http), manual(http, "Second")
    ok(hold(http, key), 201)
    shown = ok(preview(http, key, "update", "AAPL,4,100,400\n"))
    assert apply(http, second, shown).status_code == 409
    ok(http.put(f"/api/live/accounts/{key}/holdings/AAPL", json={"quantity": "11"}))
    stale = apply(http, key, shown)
    assert stale.status_code == 409 and "changed since this preview" in stale.json()["detail"]
    assert held(db) == {"AAPL": ("11", None)}
    shown = ok(preview(http, key, "update", "AAPL,4,100,400\n"))
    live_accounts._previews[shown["preview_id"]]["expires"] = 0
    assert apply(http, key, shown).status_code == 409
    assert apply(http, key, {"preview_id": "unknown"}).status_code == 409
    assert held(db) == {"AAPL": ("11", None)}


def test_an_import_keeps_the_cost_the_file_states(db, http):
    key = manual(http)
    data = ("Symbol,Quantity,Value $,Gain/Loss $,Cost Basis,Unit Cost\n"
            "AAPL,10,1100,50,1000,\nMSFT,10,0,50,1000,\nNVDA,4,500,20,,100\nAMD,2,300,100,,\nTSLA,2,0,5,,\n")
    shown = ok(http.post(f"/api/live/accounts/{key}/import/preview", json=dict(mode="update", data=data)))
    assert {item["symbol"]: item["after"]["basis"] for item in shown["rows"]["added"]} == {
        "AAPL": "1000", "MSFT": "1000", "NVDA": "400", "AMD": "200"}
    assert [(item["symbol"], item["reason"]) for item in shown["rows"]["rejected"]] == [("TSLA", "Reported gain exceeds value.")]


def test_cash_in_the_file_is_reported_not_applied(db, http):
    key = manual(http, cash="10")
    data = "Symbol,Quantity,Value $,Cost Basis\nAAPL,1,100,90\nCASH,,500,\n"
    shown = ok(http.post(f"/api/live/accounts/{key}/import/preview", json=dict(mode="update", data=data)))
    assert shown["totals"]["csv_cash"] == "500.00" and any("$500.00 in cash" in text for text in shown["warnings"])
    ok(apply(http, key, shown))
    assert rows(db, "SELECT manual_cash FROM live_accounts") == [("10.00",)]


# ------------------------------------------------------------------------------- brokerage connections

def test_connecting_shows_masks_and_links_only_what_is_chosen(db, http, brokers):
    sign_in_schwab(http)
    shown = ok(http.post("/api/live/brokers/schwab/connect"))
    assert shown["connected"] and [(a["mask"], a["linked"]) for a in shown["accounts"]] == [
        ("••2222", False), ("••4444", False), ("••6666", False)]
    assert not brokers["schwab"].read and rows(db, "SELECT count(*) FROM live_accounts") == [(0,)]
    chosen = shown["accounts"][1]["fingerprint"]
    account, = ok(claim(http, "schwab", chosen), 201)["accounts"]
    assert (account["name"], account["execution"], account["provider"]) == ("Schwab ••4444", "none", "schwab")
    listed, = ok(http.get("/api/live/brokers/accounts"))["providers"]
    assert [a["fingerprint"] for a in listed["accounts"]] == [chosen]
    assert set(brokers["schwab"].read) == {chosen} and not brokers["webull"].listed
    unlinked = shown["accounts"][0]["fingerprint"]
    assert http.get(f"/api/live/brokers/accounts/{unlinked}/balances").status_code == 404
    assert ok(http.get(f"/api/live/brokers/accounts/{chosen}/balances"))["balances"]["equity"] == "1234.567"
    stored = " ".join(str(row) for row in rows(db, "SELECT * FROM live_accounts"))
    assert not any(number in stored for number in brokers["schwab"].numbers)
    assert claim(http, "schwab", "0" * 64).status_code == 404


def test_each_account_keeps_its_own_capabilities(http, brokers):
    assert [a["capabilities"]["settled_cash"] for a in link(http, "webull", 3)] == [False, True, False]


def test_a_login_belongs_to_the_profile_that_connected_it(db, http, other, brokers):
    account, = link(http)
    listed = brokers["schwab"].listed
    for path, body in (("connect", None), ("discover", None), ("refresh", None), ("disconnect", None),
                       ("release", {"confirm": True}), ("accounts", {"accounts": [{"fingerprint": account["fingerprint"]}]})):
        assert other.post(f"/api/live/brokers/schwab/{path}", json=body).status_code == 409, path
    assert brokers["schwab"].listed == listed
    assert ok(other.get("/api/live/brokers/accounts"))["providers"] == []
    assert other.get(f"/api/live/brokers/accounts/{account['fingerprint']}/balances").status_code == 404
    assert ok(other.get("/api/live/accounts"))["providers"] == [
        dict(provider="schwab", configured=True, connected=False, owned=False, available=False),
        dict(provider="webull", configured=False, connected=False, owned=False, available=True)]
    link(other, "webull")
    assert len(ok(http.get("/api/live/brokers/accounts"))["providers"]) == 1


@pytest.mark.parametrize("provider, names", [
    ("schwab", dict(SCHWAB_CLIENT_ID="key-fixture", SCHWAB_CLIENT_SECRET="secret-fixture")),
    ("webull", dict(WEBULL_LIVE_READ_ENABLED="1", WEBULL_LIVE_APP_KEY="key-fixture", WEBULL_LIVE_APP_SECRET="secret-fixture"))])
def test_a_provider_is_configured_only_with_every_setting_it_needs(http, brokers, monkeypatch, provider, names):
    def shown():
        response = http.get("/api/live/accounts")
        assert "fixture" not in response.text               # says whether, never what
        return next(p["configured"] for p in ok(response)["providers"] if p["provider"] == provider)
    for name, value in names.items():
        monkeypatch.setenv(name, value)
    assert shown() is True
    for name, value in names.items():
        for missing in ("", "0") if value == "1" else ("",):
            monkeypatch.setenv(name, missing)
            assert shown() is False, name
        monkeypatch.setenv(name, value)
    assert brokers[provider].listed == 0                    # no broker is asked


def test_discovery_and_claiming_need_a_connection(http, brokers):
    for path, body in (("discover", None), ("refresh", None), ("disconnect", None), ("release", {"confirm": True}),
                       ("accounts", {"accounts": [{"fingerprint": "a" * 64}]})):
        assert http.post(f"/api/live/brokers/webull/{path}", json=body).status_code == 409, path
    assert not brokers["webull"].listed
    assert http.post("/api/live/brokers/etrade/connect").status_code == 422


@pytest.mark.parametrize("state", [State.NOT_CONFIGURED, State.AUTH_EXPIRED, State.PROVIDER_ERROR, State.RATE_LIMITED])
@pytest.mark.parametrize("provider", ["schwab", "webull"])
def test_a_failed_connect_holds_nothing(db, http, other, brokers, provider, state):
    if provider == "schwab":
        sign_in_schwab(http)
    brokers[provider].fail = BrokerError(state, "refused")
    shown = ok(http.post(f"/api/live/brokers/{provider}/connect"))
    assert (shown["state"], shown["connected"], shown["accounts"]) == (state, False, [])
    assert rows(db, "SELECT count(*) FROM broker_bindings WHERE connected_at IS NOT NULL") == [(0,)]
    assert http.post(f"/api/live/brokers/{provider}/discover").status_code == 409
    brokers[provider].fail, listed = None, brokers[provider].listed
    broker_service.get_service().reset(provider)            # as a new sign-in does: ends the back-off
    asyncio.run(broker_service.get_service().discover(provider))
    assert brokers[provider].listed == listed               # still nothing asks this broker until the next connect
    link(other, provider)


def test_a_failed_reconnect_keeps_a_working_connection(http, brokers):
    account, = link(http, "webull")
    brokers["webull"].fail = BrokerError(State.PROVIDER_ERROR, "refused")
    assert ok(http.post("/api/live/brokers/webull/connect"))["connected"]
    brokers["webull"].fail = None
    ok(http.post("/api/live/brokers/webull/refresh"))
    assert ok(http.get("/api/live/accounts"))["accounts"][0]["status"] == "active"


def test_disconnect_archives_and_keeps_the_provider_disconnected(db, http, brokers, tmp_path):
    account, = link(http)
    after = ok(http.post("/api/live/brokers/schwab/disconnect"))
    assert after["accounts"][0]["status"] == "archived" and not after["providers"][0]["connected"]
    listed = brokers["schwab"].listed
    assert broker_service.get_service().identities.resolve("schwab", account["fingerprint"]) is None

    def refused():
        assert ok(http.get("/api/live/brokers/status"))["providers"] == []
        assert http.get(f"/api/live/brokers/accounts/{account['fingerprint']}/balances").status_code == 404
        for path in ("discover", "refresh"):
            assert http.post(f"/api/live/brokers/schwab/{path}").status_code == 409
        assert brokers["schwab"].listed == listed
    refused()
    ids = broker_service.get_service().identities
    broker_service.set_service(broker_service.BrokerService(list(brokers.values()), ids))       # a restart
    refused()


def test_reconnecting_reuses_the_archived_row(db, http, other, brokers):
    first, = link(http)
    ok(http.post("/api/live/brokers/schwab/refresh"))
    ok(http.post("/api/live/brokers/schwab/disconnect"))
    again, = link(http)
    assert again["id"] == first["id"] and again["status"] == "active" and again["archived_at"] is None
    assert len(ok(http.get(f"/api/live/accounts/{first['id']}/valuations"))["valuations"]) == 1
    ok(http.post("/api/live/brokers/schwab/disconnect"))
    moved, = link(other)                                    # another profile gets a row of its own
    assert moved["id"] != first["id"] and moved["fingerprint"] == first["fingerprint"]
    assert ok(other.get(f"/api/live/accounts/{moved['id']}/valuations"))["valuations"] == []
    assert rows(db, "SELECT count(*) FROM live_accounts") == [(2,)]


def test_reconnecting_alone_does_not_make_archived_accounts_readable(http, brokers):
    account, = link(http)
    ok(http.post("/api/live/brokers/schwab/disconnect"))
    shown = ok(http.post("/api/live/brokers/schwab/connect"))
    assert not any(choice["linked"] for choice in shown["accounts"])
    assert ok(http.get("/api/live/brokers/accounts"))["providers"] == []
    assert http.get(f"/api/live/brokers/accounts/{account['fingerprint']}/balances").status_code == 404
    assert http.post("/api/live/brokers/schwab/refresh").status_code == 409


def test_refresh_saves_one_total(db, http, brokers):
    account, = link(http, "webull")
    ok(http.post("/api/live/brokers/webull/refresh"))
    brokers["webull"].equity = D("2000")
    assert ok(http.post("/api/live/brokers/webull/refresh"))["state"] == "connected"
    saved, = ok(http.get(f"/api/live/accounts/{account['id']}/valuations"))["valuations"]
    assert saved == dict(day="2026-12-23", equity="2000.00", cash=None, positions_value=None, source="broker",
                         as_of="2026-12-23T15:00:00.000000+00:00")


def test_an_unstated_equity_is_not_saved_as_zero(db, http, brokers):
    link(http)
    brokers["schwab"].equity = None
    ok(http.post("/api/live/brokers/schwab/refresh"))
    assert rows(db, "SELECT count(*) FROM manual_valuations") == [(0,)]


def test_the_service_closes_with_the_app(brokers):
    asyncio.run(main._shutdown([], asyncio.Event()))
    assert brokers["schwab"].closed and brokers["webull"].closed


# ------------------------------------------------------------------------------- retirement accounts

def shown_account(http, key):
    account = next(a for a in ok(http.get("/api/live/accounts"))["accounts"] if a["id"] == key)
    return account["account_class"], account["account_type"], account["execution"]


def test_an_account_is_retirement_until_the_owner_says_taxable(http, brokers):
    """Schwab calls an IRA "cash" or "margin", so what the broker says never makes an account tradable."""
    account, = link(http)
    key, connected = account["id"], "/api/live/brokers/schwab/"
    for kind in ("cash", "margin"):
        brokers["schwab"].types["11112222"] = kind
        ok(http.post(connected + "refresh"))
        assert shown_account(http, key) == ("retirement", "ira", "none")
    ok(http.post(connected + "disconnect"))
    link(http)
    assert shown_account(http, key) == ("retirement", "ira", "none")
    ok(http.post(connected + "disconnect"))
    link(http, account_class="taxable")                     # adding it again does not lift the mark; the class route does
    assert shown_account(http, key) == ("retirement", "ira", "none")
    changed = ok(http.put(f"/api/live/accounts/{key}/class", json={"account_class": "taxable"}))
    assert (changed["account_class"], changed["account_type"], changed["execution"]) == ("taxable", "unknown", "none")
    ok(http.post(connected + "refresh"))
    assert shown_account(http, key) == ("taxable", "margin", "locked")
    ok(http.put(f"/api/live/accounts/{key}/class", json={"account_class": "retirement"}))
    ok(http.post(connected + "refresh"))
    assert shown_account(http, key) == ("retirement", "ira", "none")


def test_a_taxable_account_is_locked_once_its_type_is_known(http, brokers):
    account, = link(http, account_class="taxable")
    assert shown_account(http, account["id"]) == ("taxable", "unknown", "none")
    brokers["schwab"].types["11112222"] = "cash"
    ok(http.post("/api/live/brokers/schwab/refresh"))
    assert shown_account(http, account["id"]) == ("taxable", "cash", "locked")
    ok(http.post("/api/live/brokers/schwab/disconnect"))
    link(http)                                              # no class: read-only
    assert shown_account(http, account["id"]) == ("retirement", "ira", "none")


def test_a_broker_that_says_ira_overrules_taxable(http, brokers):
    brokers["webull"].types.update({"11112222": "ira", "33334444": "margin"})
    stated, plain = link(http, "webull", 2, account_class="taxable")
    assert shown_account(http, stated["id"]) == ("retirement", "ira", "none")
    assert shown_account(http, plain["id"]) == ("taxable", "margin", "locked")
    ok(http.put(f"/api/live/accounts/{stated['id']}/class", json={"account_class": "taxable"}))
    brokers["webull"].types["33334444"] = "ira"
    ok(http.post("/api/live/brokers/webull/refresh"))
    for account in (stated, plain):
        assert shown_account(http, account["id"]) == ("retirement", "ira", "none")


def test_the_class_is_for_active_brokerage_accounts(http, brokers):
    key, url = manual(http), "/api/live/accounts/{}/class"
    assert http.put(url.format(key), json={"account_class": "taxable"}).status_code == 409
    account, = link(http)
    for bad in ({}, {"account_class": "ira"}, {"account_class": None}):
        assert http.put(url.format(account["id"]), json=bad).status_code == 422
    both = [dict(fingerprint=account["fingerprint"], account_class=c) for c in ("taxable", "retirement")]
    assert http.post("/api/live/brokers/schwab/accounts", json={"accounts": both}).status_code == 422
    ok(http.post("/api/live/brokers/schwab/disconnect"))
    assert http.put(url.format(account["id"]), json={"account_class": "taxable"}).status_code == 409


# ------------------------------------------------------------------------------- who holds a login

def test_only_the_profile_that_signed_in_to_schwab_can_connect_it(http, other, brokers, oauth):
    sign_in_schwab(http, "mine")
    assert ok(http.get("/api/live/accounts"))["providers"][0] == dict(
        provider="schwab", configured=True, connected=False, owned=True, available=True)
    assert other.post("/api/live/brokers/schwab/connect").status_code == 409                # before the owner connects
    link(http)
    ok(http.post("/api/live/brokers/schwab/disconnect"))
    assert other.post("/api/live/brokers/schwab/connect").status_code == 409                # and after a disconnect
    assert brokers["schwab"].listed == 2
    sign_in_schwab(other, "theirs")
    assert oauth.saved() == "refresh-theirs"
    assert http.post("/api/live/brokers/schwab/connect").status_code == 409
    link(other)


def test_a_schwab_login_nobody_signed_in_to_here_cannot_be_connected(http, brokers, oauth):
    """For example the login from before LIVE accounts existed."""
    assert http.post("/api/live/brokers/schwab/connect").status_code == 409 and not brokers["schwab"].listed


def test_webull_stays_reserved_until_its_profile_releases_it(http, other, brokers):
    link(http, "webull")
    release = "/api/live/brokers/webull/release"
    assert http.post(release, json={"confirm": True}).status_code == 409                    # still connected
    ok(http.post("/api/live/brokers/webull/disconnect"))
    listed = brokers["webull"].listed
    assert other.post("/api/live/brokers/webull/connect").status_code == 409
    assert other.post(release, json={"confirm": True}).status_code == 409
    for unconfirmed in ({}, {"confirm": False}, None):
        assert http.post(release, json=unconfirmed).status_code == 422
    assert brokers["webull"].listed == listed
    assert ok(http.post(release, json={"confirm": True}))["providers"][1] == dict(
        provider="webull", configured=False, connected=False, owned=False, available=True)
    link(other, "webull")
    assert http.post("/api/live/brokers/webull/connect").status_code == 409


def test_a_released_schwab_login_needs_a_new_sign_in(http, other, brokers):
    sign_in_schwab(http)
    ok(http.post("/api/live/brokers/schwab/release", json={"confirm": True}))
    for caller in (http, other):
        assert caller.post("/api/live/brokers/schwab/connect").status_code == 409


# ------------------------------------------------------------------------------- Schwab sign-in

def test_schwab_sign_in_needs_a_password_protected_session(db, oauth):
    for token in (None, auth.create_session(db, DEFAULT_PROFILE_ID)[0]):
        caller = client(token, {})
        assert caller.get("/api/schwab/login", follow_redirects=False).status_code == 401
        assert caller.post("/api/schwab/authorize", json={"redirect_url": redirect("x")}).status_code == 401
    assert not oauth.listeners and not oauth.tokens.codes


def test_a_finished_login_resets_the_brokerage_reader(http, brokers, oauth, monkeypatch):
    resets, real = [], broker_service.BrokerService.reset
    monkeypatch.setattr(broker_service.BrokerService, "reset", lambda self, name: (resets.append(name), real(self, name))[1])
    state = begin(http)
    assert not resets
    ok(finish(http, state))
    assert set(resets) == {"schwab"} and not resets.clear()
    asyncio.run(oauth.listeners[0].authorize(redirect(begin(http), "two")))                 # the loopback listener
    assert set(resets) == {"schwab"} and oauth.saved() == "refresh-two"


def test_a_sign_in_needs_its_own_unused_state(http, other, oauth):
    mine, theirs = begin(http), begin(other)
    for state in (None, "forged", theirs):
        assert finish(http, state).status_code == 400, state
        with pytest.raises(Exception, match="Start the Schwab login again"):
            asyncio.run(oauth.listeners[0].authorize(redirect(None if state == theirs else state)))
    assert not oauth.tokens.codes and oauth.saved() is None
    ok(finish(http, mine, "mine"))
    assert finish(http, mine, "again").status_code == 400
    assert oauth.tokens.codes == ["mine"]


def test_one_listener_finishes_the_login_of_whoever_started_it(http, other, brokers, oauth):
    begin(http)
    state = begin(other)
    asyncio.run(oauth.listeners[0].authorize(redirect(state, "theirs")))        # the first listener is still the one open
    assert http.post("/api/live/brokers/schwab/connect").status_code == 409
    ok(other.post("/api/live/brokers/schwab/connect"))


def test_connecting_cancels_another_profiles_open_sign_in(http, other, brokers, oauth):
    state = begin(other)
    link(http)
    with pytest.raises(Exception, match="Start the Schwab login again"):
        asyncio.run(oauth.listeners[0].authorize(redirect(state, "late")))
    assert oauth.saved() == "refresh-one" and oauth.tokens.codes == ["one"]
    assert finish(other, state, "late").status_code == 409
    assert paper(other).get("/api/schwab/login", follow_redirects=False).status_code == 409
    ok(finish(http, begin(http), "renewed"))                # the connected profile can renew its own login
    assert oauth.saved() == "refresh-renewed" and ok(http.post("/api/live/brokers/schwab/refresh"))["state"] == "connected"


@pytest.mark.parametrize("route", ["listener", "paste"])
def test_a_connect_during_the_token_exchange_wins(http, other, brokers, oauth, route):
    """The exchange waits on Schwab without the lock; what it brings back is checked again before it is saved."""
    sign_in_schwab(http)
    state = begin(other)
    oauth.tokens.during = lambda: ok(http.post("/api/live/brokers/schwab/connect"))
    if route == "paste":
        assert finish(other, state, "late").status_code == 409
    else:
        with pytest.raises(Exception, match="disconnect"):
            asyncio.run(oauth.listeners[0].authorize(redirect(state, "late")))
    assert oauth.tokens.codes == ["one", "late"] and oauth.saved() == "refresh-one"
    assert oauth.client._token["refresh_token"] == "refresh-one"
    ok(http.post("/api/live/brokers/schwab/discover"))


def test_a_login_is_saved_only_in_the_providers_turn(http, oauth):
    state = begin(http)

    async def scenario():
        async with live_accounts.turns["schwab"]:           # a connect or disconnect is under way
            login = asyncio.create_task(oauth.listeners[0].authorize(redirect(state)))
            await asyncio.sleep(0.2)
            assert oauth.tokens.codes == ["one"] and oauth.saved() is None
        await login
    asyncio.run(scenario())
    assert oauth.saved() == "refresh-one"


def test_a_paste_from_a_signed_out_browser_is_401(db, http, oauth):
    state = begin(http)
    oauth.tokens.during = lambda: auth.sign_out(db, http.cookies[auth.COOKIE_NAME])
    assert finish(http, state).status_code == 401
    assert oauth.saved() is None


def test_a_sign_out_during_a_sign_in_ends_it(db, http, oauth):
    state = begin(http)
    oauth.tokens.during = lambda: auth.sign_out(db, http.cookies[auth.COOKIE_NAME])
    with pytest.raises(Exception, match="Sign in"):
        asyncio.run(oauth.listeners[0].authorize(redirect(state)))
    assert oauth.saved() is None


def test_an_interrupted_save_leaves_the_login_without_an_owner(http, other, brokers, oauth, monkeypatch):
    sign_in_schwab(http)
    state = begin(other)
    monkeypatch.setattr(schwab, "write_token_file", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    assert finish(other, state, "theirs").status_code == 503
    for caller in (http, other):
        assert caller.post("/api/live/brokers/schwab/connect").status_code == 409


def test_a_token_refresh_never_replaces_a_newer_login(http, other, oauth):
    sign_in_schwab(http, "old")
    oauth.client._token["access_expires_at"] = 0
    state = begin(other)
    oauth.tokens.during = lambda: ok(finish(other, state, "new"))
    assert asyncio.run(oauth.client.access_token()) == "access-new"
    assert oauth.saved() == "refresh-new"


# ------------------------------------------------------------------------------- two requests about one login at once

def binding(db, provider):
    """(login of the owner, whether it is connected)"""
    row, = rows(db, """SELECT p.login, b.connected_at IS NOT NULL FROM (SELECT ? AS provider) LEFT JOIN broker_bindings b
                       USING (provider) LEFT JOIN profile_credentials p ON p.profile_id=b.token_owner""", provider)
    return row


def meanwhile(monkeypatch, action, *, method="discover", when="after"):
    """Run ``action`` once: just before the next broker read starts, right after it has answered, or only when the route
    already has the answer and waits for its turn."""
    real, todo = getattr(broker_service.BrokerService, method), [action]
    if when == "answered":
        answered = live_routes._answer

        async def late(*args):
            answer = await answered(*args)
            if todo:
                todo.pop()()
            return answer
        return monkeypatch.setattr(live_routes, "_answer", late)

    async def wrapped(self, *args, **options):
        mine = todo.pop() if todo else None
        if mine and when == "before":
            mine()
            await asyncio.sleep(0)              # a real change comes from another task, so this one is resumed after it
        answer = await real(self, *args, **options)
        if mine and when == "after":
            mine()
        return answer
    monkeypatch.setattr(broker_service.BrokerService, method, wrapped)


def agree(http, brokers, provider, connected):
    """The registry and the broker service say the same about this profile's connection."""
    assert next(p for p in ok(http.get("/api/live/accounts"))["providers"] if p["provider"] == provider)["connected"] is connected
    listed = brokers[provider].listed
    asyncio.run(broker_service.get_service().discover(provider))
    assert (brokers[provider].listed > listed) is connected


@pytest.mark.parametrize("route", ["listener", "paste"])
def test_a_cancelled_sign_in_never_changes_who_owns_the_login(db, http, other, brokers, oauth, route):
    sign_in_schwab(http)
    before, state = rows(db, "SELECT token_owner, owned_at FROM broker_bindings"), begin(other)

    def connect_and_disconnect():
        for step in ("connect", "disconnect"):
            ok(http.post(f"/api/live/brokers/schwab/{step}"))
    oauth.tokens.during = connect_and_disconnect
    if route == "paste":
        assert finish(other, state, "late").status_code == 400
    else:
        with pytest.raises(Exception, match="Start the Schwab login again"):
            asyncio.run(oauth.listeners[0].authorize(redirect(state, "late")))
    assert oauth.saved() == "refresh-one" and rows(db, "SELECT token_owner, owned_at FROM broker_bindings") == before
    assert ok(http.post("/api/live/brokers/schwab/connect"))["connected"]


@pytest.mark.parametrize("when", ["before", "after", "answered"])
@pytest.mark.parametrize("provider", ["schwab", "webull"])
def test_a_disconnect_during_a_reconnect_wins(http, brokers, monkeypatch, provider, when):
    link(http, provider)
    meanwhile(monkeypatch, lambda: ok(http.post(f"/api/live/brokers/{provider}/disconnect")), when=when)
    assert http.post(f"/api/live/brokers/{provider}/connect").status_code == 409
    agree(http, brokers, provider, False)
    link(http, provider)
    agree(http, brokers, provider, True)


@pytest.mark.parametrize("when", ["before", "after", "answered"])
def test_of_two_profiles_connecting_webull_only_one_is_told_so(db, http, other, brokers, monkeypatch, when):
    brokers["webull"].fail = BrokerError(State.PROVIDER_ERROR, "refused")

    def the_other_one():
        brokers["webull"].fail = None
        assert ok(other.post("/api/live/brokers/webull/connect"))["connected"]
    meanwhile(monkeypatch, the_other_one, when=when)
    assert http.post("/api/live/brokers/webull/connect").status_code == 409
    agree(other, brokers, "webull", True)
    assert not ok(http.get("/api/live/accounts"))["providers"][1]["connected"]


@pytest.mark.parametrize("connects", [False, True])
@pytest.mark.parametrize("when", ["before", "after", "answered"])
def test_a_new_login_ends_the_previous_owners_connect(db, http, other, brokers, oauth, monkeypatch, when, connects):
    sign_in_schwab(http, "mine")
    state = begin(other)

    def sign_in():
        ok(finish(other, state, "theirs"))
        if connects:
            ok(other.post("/api/live/brokers/schwab/connect"))
    meanwhile(monkeypatch, sign_in, when=when)
    assert http.post("/api/live/brokers/schwab/connect").status_code == 409
    # The broker was asked for the first profile only with its own login.
    assert brokers["schwab"].listed == (when != "before") + connects
    agree(other, brokers, "schwab", connects)
    assert binding(db, "schwab")[1] == connects and ok(other.post("/api/live/brokers/schwab/connect"))["connected"]


def test_an_own_new_login_during_a_connect_needs_a_new_attempt(http, brokers, monkeypatch):
    sign_in_schwab(http, "one")
    meanwhile(monkeypatch, lambda: sign_in_schwab(http, "two"))
    assert http.post("/api/live/brokers/schwab/connect").status_code == 409
    agree(http, brokers, "schwab", False)
    link(http)


def test_a_release_during_a_connect_is_not_undone(db, http, other, brokers, monkeypatch):
    link(http, "webull")
    ok(http.post("/api/live/brokers/webull/disconnect"))
    meanwhile(monkeypatch, lambda: ok(http.post("/api/live/brokers/webull/release", json={"confirm": True})))
    assert http.post("/api/live/brokers/webull/connect").status_code == 409
    assert binding(db, "webull") == (None, 0)
    agree(http, brokers, "webull", False)
    link(other, "webull")


def test_the_newer_of_two_connects_counts(http, brokers, monkeypatch):
    meanwhile(monkeypatch, lambda: ok(http.post("/api/live/brokers/webull/connect")))
    assert http.post("/api/live/brokers/webull/connect").status_code == 409
    agree(http, brokers, "webull", True)


@pytest.mark.parametrize("change", ["reconnect", "sign in"])
@pytest.mark.parametrize("when", ["before", "after", "answered"])
def test_nothing_read_from_an_earlier_connection_is_saved(db, http, brokers, monkeypatch, when, change):
    link(http, account_class="taxable")
    found = ok(http.post("/api/live/brokers/schwab/discover"))["accounts"]
    tables = [f"SELECT * FROM {name}" for name in ("live_accounts", "manual_valuations")]

    def changed():
        if change == "sign in":
            sign_in_schwab(http, "renewed")
        else:
            ok(http.post("/api/live/brokers/schwab/disconnect"))
            link(http)
        saved[:] = [rows(db, table) for table in tables]
    for method, send in (("discover", lambda: http.post("/api/live/brokers/schwab/discover")),
                         ("discover", lambda: claim(http, "schwab", found[1]["fingerprint"])),
                         ("snapshot", lambda: http.post("/api/live/brokers/schwab/refresh"))):
        saved = []
        with monkeypatch.context() as patched:
            meanwhile(patched, changed, method=method, when=when)
            assert send().status_code == 409, method
        assert saved and [rows(db, table) for table in tables] == saved
        agree(http, brokers, "schwab", True)
