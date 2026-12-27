"""Prompt 92: what an account holds, its check in the Trade Analyzer, and LIVE accounts against the indexes. Offline:
prices come from a seeded temporary cache, brokers are mocked, and the model is a stand-in that records what it was sent."""
import asyncio
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal as D
import json
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from backend import ai_router, analyzer, auth, compare, history, holdings, live_accounts, main, portfolio_review
from backend.brokers import service as broker_service
from backend.brokers.base import Balances, BrokerAccount, BrokerError, Capabilities, ConnectionState as State, Leg, Page, Position
from backend.brokers.identity import Identities, mask
from backend.holdings import Account, Holding
from backend.tests.test_compare import NOW, Schwab, at, close_of, make_book, market, trade
from backend.workspace import DEFAULT_PROFILE_ID

market = market                         # the fixture: SPY ends at 110 after 100, AAPL at 9 after 10
CALL = "AAPL270115C00010000"
FACTS = dict(return_1y_pct=20, relative_1y_pct=5, trend="up", vs_sma200_pct=8, from_52w_high_pct=-4, volatility_pct=1.5,
             return_3m_pct=3, relative_3m_pct=1)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(compare, "_client", Schwab())
    monkeypatch.setattr(compare, "_cache", {})
    monkeypatch.setattr(portfolio_review, "_answers", {})
    monkeypatch.setattr(portfolio_review, "_calendar", lambda: [])


class Model:
    """Stands in for OpenAI and keeps what it was sent."""

    def __init__(self, summary="Fine.", notes=(), error=None):
        self.reply, self.error, self.sent = json.dumps(dict(summary=summary, notes=list(notes))), error, []

    async def __call__(self, payload, *, instructions, schema, name, environment):
        self.sent.append(payload)
        self.environment = environment
        if self.error:
            raise self.error
        return "gpt-test", self.reply


def paper(db, book):
    return portfolio_review.paper_account(db, book)


def review(db, account, ask=None):
    return asyncio.run(portfolio_review.review(db, account, now=NOW, ask=ask or Model()))


def account(*items, cash=0.0, **more):
    return Account("a", "Mine", items, cash, **more)


def rows(db, sql, *args):
    with closing(sqlite3.connect(db)) as c, c:
        return c.execute(sql, args).fetchall()


# ---------------------------------------------------------------------------- what an account holds

def test_an_imported_portfolio_has_its_average_prices(market):
    book = make_book(market, "25", "Symbol,Quantity,Value $,Cost Basis\nAAPL,10,50,40\nMSFT,2,300,500\n")
    found = paper(market, book)
    assert sorted(found.holdings, key=lambda item: item.symbol) == [Holding("AAPL", "stock", 10, 40), Holding("MSFT", "stock", 2, 500)]
    assert (found.name, found.cash, found.automated, found.readable) == ("Mine", 25, False, True)


def test_option_contracts_have_their_last_bid(market):
    book = make_book(market)
    rows(market, "INSERT INTO contracts VALUES (?,?,2,'300','2.00',?)", book, CALL, at(date(2026, 12, 9), 15))
    assert paper(market, book).holdings == (Holding(CALL, "option", 2, 300, 400),)


def test_a_webull_paper_account_is_read_from_its_last_snapshot(market):
    book = make_book(market)
    snapshot = dict(cash="150", position_details=[
        dict(symbol="AAPL", instrument="EQUITY", shares=10, basis="80", value="90"),
        dict(symbol="BRK/B", instrument="EQUITY", shares=1, basis="400", value="410"),
        dict(symbol=CALL, instrument="OPTION", shares=1, basis="100", value="120")])
    rows(market, "INSERT INTO sandbox_book VALUES (?,'f',?)", book, json.dumps(snapshot))
    found = paper(market, book)
    assert found.cash == 150 and {item.symbol: item.kind for item in found.holdings} == {
        "AAPL": "stock", "BRK.B": "stock", CALL: "option"}
    assert found.holdings[0] == Holding("AAPL", "stock", 10, 80, 90)
    for day, value in ((date(2026, 12, 9), 1000), (date(2026, 12, 16), 990)):
        rows(market, """INSERT INTO standing_portfolio_days (book,session,started_at,baseline,equity,peak)
                        VALUES (?,?,'',900,?,2000)""", book, day.isoformat(), str(value))
    shown = asyncio.run(compare.compare_portfolio(market, book, DEFAULT_PROFILE_ID, "1M", now=NOW))
    apple = next(row for row in shown["holdings"] if row["symbol"] == "AAPL")
    assert (apple["average"], apple["price"], apple["gain"], apple["change"]) == (8, 9, 12.5, -25), "since the first day kept"
    assert shown["lines"][0]["change"] == -1 and shown["assumed"] is None and shown["cost_level"] is None


def test_the_same_stock_in_two_accounts_is_one_holding():
    one, two = account(Holding("AAPL", "stock", 10, 100, 120)), account(Holding("AAPL", "stock", 5, 60, None), Holding("X", "stock", 1, 1, 1))
    assert holdings.together([one, two]) == (Holding("AAPL", "stock", 15, 160, None), Holding("X", "stock", 1, 1, 1))
    assert holdings.together([one, account(Holding("AAPL", "stock", -10, -90, -120))]) == ()
    assert holdings.together([account(Holding("AAPL", "stock", 1, None, 1)), one])[0].cost is None


# ---------------------------------------------------------------------------- LIVE accounts

class Broker:
    """One mocked login with two accounts."""
    order_days = 7

    def __init__(self, ids, positions, fail=None):
        self.ids, self.rows, self.fail, self.provider = ids, positions, fail, "schwab"
        self.numbers = ("11112222", "33334444")
        self.fingerprints = ids.remember("schwab", [dict(id=n, number=n, hash=None) for n in self.numbers])

    async def accounts(self):
        return tuple(BrokerAccount("schwab", f, mask(n)) for f, n in zip(self.fingerprints, self.numbers))

    async def balances(self, fingerprint):
        return Balances(as_of=datetime.now(UTC), equity=D(1000), cash=D(100))

    async def positions(self, fingerprint):
        if self.fail:
            raise self.fail
        return Page(self.rows if fingerprint == self.fingerprints[0] else ())

    async def orders(self, fingerprint, since, until):
        return Page(())

    def describe(self, account):
        return account

    def capabilities(self, fingerprint):
        return Capabilities(fills="executions", settled_cash=False, positions_day_pnl=False)

    def login_stamp(self):
        return 1

    def drop_cached(self):
        pass

    async def aclose(self):
        pass


POSITIONS = (
    Position("AAPL", "equity", long_quantity=D(100), average_price=D("7.50"), market_value=D(890), open_pnl=D(140)),
    Position(CALL, "option", long_quantity=D(1), average_price=D("1.50"), market_value=D(200), multiplier=D(100)),
    Position("AAPL spread", "option", long_quantity=D(1), market_value=D(50), open_pnl=D(-10), legs=(Leg(CALL), Leg(CALL))),
    Position("MSFT", "equity"))


@pytest.fixture
def owner(market):
    return auth.create_account(market, auth.SignUp(display_name="Owner", login="owner@example.test", password="Rudder!Lake7"))["id"]


@pytest.fixture
def linked(market, owner, tmp_path):
    def link(positions=POSITIONS, fail=None):
        ids = Identities(tmp_path / "fingerprint.key")
        broker = Broker(ids, positions, fail)
        broker_service.set_service(broker_service.BrokerService([broker], ids))
        rows(market, "INSERT INTO broker_bindings (provider,token_owner,connected_at) VALUES ('schwab',?,'2026-12-23T12:00:00+00:00')", owner)
        for index, fingerprint in enumerate(broker.fingerprints):
            rows(market, """INSERT INTO live_accounts (id,profile,kind,provider,fingerprint,mask,name,account_class,created_at)
                            VALUES (?,?,'broker','schwab',?,?,?,'taxable','2026-12-23T12:00:00+00:00')""",
                 "lv_" + str(index) * 32, owner, fingerprint, f"••{index}", f"Schwab {index}")
        return broker
    yield link
    broker_service.set_service(None)


def by_hand(db, owner, *items, cash="0"):
    key = live_accounts.create(db, owner, "Fidelity", cash=D(cash))["id"]
    for symbol, quantity, cost in items:
        rows(db, """INSERT INTO manual_holdings (account,instrument,asset_type,quantity,cost_basis,updated_at)
                    VALUES (?,?,'equity',?,?,'2026-12-23T12:00:00+00:00')""", key, symbol, quantity, cost)
    return key


def live(db, owner, account="all"):
    return asyncio.run(holdings.live(db, owner, account))


def test_broker_positions_become_holdings(market, owner, linked):
    linked()
    first, second = live(market, owner)
    assert first.holdings == (Holding("AAPL", "stock", 100, 750, 890), Holding(CALL, "option", 1, 150, 200),
                              Holding("AAPL SPREAD", "option", 1, 60, 50)), "a position without a quantity says nothing"
    assert first.cash == 100 and second.holdings == () and second.readable
    assert [one.name for one in live(market, owner, "lv_" + "1" * 32)] == ["Schwab 1"]
    with pytest.raises(LookupError):
        live(market, owner, "lv_" + "2" * 32)
    with pytest.raises(LookupError):
        live(market, DEFAULT_PROFILE_ID, "lv_" + "0" * 32)


def test_an_account_that_cannot_be_read_says_so(market, owner, linked):
    linked(fail=BrokerError(State.AUTH_EXPIRED, "Sign in to Schwab again."))
    by_hand(market, owner, ("AAPL", "10", "50"))
    broker, _, manual = live(market, owner)
    assert not broker.readable and broker.holdings == () and broker.note.startswith("Schwab 0 could not be read.")
    assert manual.readable and manual.holdings[0].symbol == "AAPL"
    whole = holdings.as_one([broker, manual], "All")
    assert whole.readable and whole.holdings == manual.holdings and "Schwab 0" in whole.note
    assert not holdings.as_one([broker, broker], "All").readable
    assert holdings.as_one([], "All").note == "There is no LIVE account yet."


def compare_live(db, owner, account="all", key="1M"):
    return asyncio.run(compare.compare_live(db, account, owner, key, now=NOW))


def test_a_live_account_is_compared_with_what_it_holds_today(market, owner, linked):
    linked()
    found = compare_live(market, owner, "lv_" + "0" * 32)
    mine, spy = found["lines"]
    # 100 shares went from 10 to 9 beside 100 in cash. They cost 7.50 each.
    assert mine["change"] == pytest.approx(-100 / 1100 * 100, abs=1e-3) and spy["change"] == 10
    assert found["start"] == close_of(date(2026, 11, 13)) and found["assumed"] == found["through"]
    assert found["cost_level"] == pytest.approx(-250 / 1100 * 100, abs=1e-3)
    assert found["gain"]["percent"] == pytest.approx((900 + 200 + 50 - 960) / 960 * 100, abs=1e-3)
    apple = found["holdings"][0]
    assert (apple["symbol"], apple["average"], apple["price"], apple["gain"], apple["change"]) == ("AAPL", 7.5, 9, 20, -10)
    assert any("Without 2 option positions" in note for note in found["notes"])
    assert any("as if you had held it the whole time" in note for note in found["notes"])
    empty = compare_live(market, owner, "lv_" + "1" * 32)
    assert empty["lines"] == [] and empty["message"] == "This account holds no stocks or funds to compare."


def test_all_live_accounts_together(market, owner, linked):
    linked()
    by_hand(market, owner, ("AAPL", "100", "1000"))
    found = compare_live(market, owner)
    assert found["holdings"][0]["quantity"] == 200 and found["holdings"][0]["average"] == 8.75
    assert any("Cash is not known" in note for note in found["notes"]) is False


def test_a_holding_without_a_price_has_no_gain(market, owner):
    """Review M2: the registry counts it at its cost, which showed as a gain of 0 % and thinned out the real one."""
    key = by_hand(market, owner, ("AAPL", "100", "600"), ("FXAIX", "10", "2000"), cash="50")
    [found] = live(market, owner, key)
    assert {item.symbol: item.value for item in found.holdings}["FXAIX"] is None
    shown = compare_live(market, owner, key)
    fund = next(row for row in shown["holdings"] if row["symbol"] == "FXAIX")
    assert (fund["average"], fund["price"], fund["gain"]) == (200, None, None)
    assert shown["gain"] == dict(percent=50, amount=300, cost=600, counted=1, holdings=2) and shown["cost_level"] is None
    assert "No closing prices for FXAIX: the last known price or cost stands in." in shown["notes"]
    checked = review(market, found)
    assert checked["totals"]["value"] == 950 and any(note.startswith("No price for FXAIX") for note in checked["notes"])


def test_nothing_to_compare_is_not_an_error(market, owner, linked):
    assert compare_live(market, owner)["message"] == "No LIVE account to compare yet."
    linked(fail=BrokerError(State.AUTH_EXPIRED, "Sign in to Schwab again."))
    assert compare_live(market, owner, "lv_" + "0" * 32)["message"].startswith("Schwab 0 could not be read.")


# ---------------------------------------------------------------------------- the rules

@pytest.mark.parametrize("known, gain, weight, status, words", [
    ({}, 10, 5, "ok", "8% above its 200-day average, 5 points ahead"),
    (dict(relative_1y_pct=0.4), 10, 5, "ok", "about level with the S&P 500"),
    (dict(trend="down", vs_sma200_pct=-12, relative_1y_pct=-30), 10, 5, "review", "12% below a falling 200-day average and 30 points behind"),
    (dict(trend="down", vs_sma200_pct=-12), 10, 5, "watch", "12% below a falling 200-day average."),
    (dict(vs_sma200_pct=-3), 10, 5, "watch", "3% below its 200-day average."),
    (dict(relative_1y_pct=-40), 10, 5, "watch", "40 points behind the S&P 500"),
    ({}, -60, 5, "review", "Down 60% from your average price."),
    (dict(vs_sma200_pct=80), 10, 5, "watch", "80% above its 200-day average: pullbacks"),
    (dict(from_52w_high_pct=-45), 10, 5, "watch", "45% below its highest close"),
    ({}, 10, 35, "watch", "35% of the account is in this one position."),
    (dict(vs_sma200_pct=None, relative_1y_pct=None, trend=None), None, None, "unknown", "Less than 200 days"),
])
def test_the_status_of_a_stock(known, gain, weight, status, words):
    found, reasons = portfolio_review.judge("AAPL", {**FACTS, **known}, gain, weight)
    assert found == status and any(words in reason for reason in reasons), reasons


def test_a_hair_below_the_average_has_words():
    """Review L1: it read "0% below its 200-day average"."""
    assert portfolio_review.judge("AAPL", {**FACTS, "vs_sma200_pct": -.3}, 10, 5) == ("watch", ["Just below its 200-day average."])
    assert portfolio_review.judge("AAPL", {**FACTS, "vs_sma200_pct": .3}, 10, 5)[1][0].startswith("Just above its 200-day average")


def test_a_broad_fund_may_be_large_and_earnings_are_named():
    assert portfolio_review.judge("VOO", FACTS, 10, 60)[0] == "ok"
    assert portfolio_review.judge("AAPL", FACTS, 10, 5, 1) == ("watch", ["Reports earnings in 1 day."])
    assert portfolio_review.judge("AAPL", FACTS, 10, 5, 0)[1] == ["Reports earnings today."]
    assert portfolio_review.judge("AAPL", FACTS, 10, 5, 40)[0] == "ok"


def test_the_facts_come_from_daily_closes(market):
    closes = asyncio.run(compare._load(market, ["AAPL", "SPY"], "1Y", NOW))
    found = portfolio_review.facts(closes["AAPL"], closes["SPY"])
    assert found["return_1y_pct"] == -10 and found["relative_1y_pct"] == -20
    assert found["return_3m_pct"] == -10 and found["relative_3m_pct"] == -20
    assert found["from_52w_high_pct"] == -25 and found["vs_sma200_pct"] < 0
    json.dumps(found, allow_nan=False)


def test_the_check_of_a_portfolio(market):
    book = make_book(market, "100", "Symbol,Quantity,Value $,Cost Basis\nAAPL,100,900,400\nNONE,5,60,100\n")
    rows(market, "INSERT INTO contracts VALUES (?,?,1,'100','1.50',?)", book, CALL, at(date(2026, 12, 9), 15))
    found = review(market, paper(market, book))
    assert [(row["symbol"], row["status"]) for row in found["holdings"]] == [("AAPL", "watch"), (CALL, "unknown"), ("NONE", "unknown")]
    apple, option, none = found["holdings"]
    assert (apple["gain"], apple["price"], apple["average"]) == (125, 9, 4)
    assert apple["weight"] == round(900 / 1150 * 100, 2) and none["weight"] is None and none["facts"] is None
    assert option["reasons"] == ["Options are not part of this check. Analyze the contract as a trade idea."]
    totals = found["totals"]
    assert totals["value"] == 1150 and totals["positions"] == 3 and totals["cash_pct"] == round(100 / 1150 * 100, 2)
    assert totals["by_status"]["watch"] == dict(count=1, weight=apple["weight"]) and totals["by_status"]["review"]["count"] == 0
    assert totals["equal_positions"] == round(1050 ** 2 / (900 ** 2 + 150 ** 2), 1)
    assert found["automated"] is False and found["through"] == close_of(date(2026, 12, 16))
    assert found["notes"] == ["Uses closing prices through Dec 16.", "No price for NONE, so the totals and shares are without it.",
                              "Stock splits since a purchase or import are not adjusted and would look like a loss."]
    json.dumps(found, allow_nan=False)


def test_accounts_that_cannot_be_checked_say_why(market, monkeypatch):
    model = Model()
    assert review(market, account(), model)["message"] == "This account holds nothing to check."
    assert review(market, account(note="Sign in again.", readable=False), model)["message"] == "Sign in again."
    monkeypatch.setattr(compare, "MAX_HELD", 0)
    assert "up to 0 stocks" in review(market, account(Holding("AAPL", "stock", 1)), model)["message"]
    assert model.sent == []


def test_a_short_position_is_not_judged(market):
    [row] = review(market, account(Holding("AAPL", "stock", -10, -100), cash=1000))["holdings"]
    assert row["status"] == "unknown" and "short position" in row["reasons"][0] and row["gain"] == 10


def test_an_account_without_a_value_has_no_weights(market):
    found = review(market, account(Holding("NONE", "stock", 5, 10)))
    assert found["totals"]["largest_pct"] is None and found["holdings"][0]["weight"] is None
    assert found["ai"] == dict(model=None, error="nothing_to_explain")


# ---------------------------------------------------------------------------- the explanation

HELD = (Holding("AAPL", "stock", 1234, 5678.9), Holding("SPY", "stock", 77, 7000))


def test_the_model_gets_no_amount_quantity_price_or_name(market):
    model = Model()
    secret = Account("lv_" + "a" * 32, "Schwab retirement 1234", HELD, 4321.55, note="Schwab retirement 1234 is old.")
    review(market, secret, model)
    [sent] = model.sent
    text = json.dumps(sent)
    for word in ("1234", "5678", "7000", "4321", "77", "lv_", "retirement", "Schwab", "quantity", "value", "cost", "price\""):
        assert word not in text, word
    assert ai_router.outbound(sent) == sent, "nothing has to be removed on the way out"
    assert {row["symbol"] for row in sent["holdings"]} == {"AAPL", "SPY"}

    def numbers(item):
        if isinstance(item, (dict, list)):
            for part in item.values() if isinstance(item, dict) else item:
                yield from numbers(part)
        elif item is not None and not isinstance(item, str):
            yield item
    assert all(type(number) is int for number in numbers(sent)), "whole percentages only"


def test_a_sentence_with_a_number_of_its_own_is_dropped(market):
    model = Model("Apple leads the losses. Expect 37.5% more. It is concentrated.",
                  [dict(index=0, note="Check why it lags. It could fall another 63%."), dict(index=99, note="No such row."),
                   dict(index="0", note="Wrong type.")])
    found = review(market, account(*HELD), model)
    assert found["summary"] == "Apple leads the losses. It is concentrated."
    noted = {row["symbol"]: row["note"] for row in found["holdings"] if row["note"]}
    assert noted == {"AAPL": "Check why it lags."}


@pytest.mark.parametrize("sentence, kept", [
    ("AAPL is up 300% since you bought it.", False), ("AAPL is 200% of the account.", False), ("You hold $40 of AAPL.", False),
    ("AAPL is worth 40 thousand.", False), ("AAPL is 7 points behind.", False), ("AAPL lost 12% in a year.", False),
    ("AAPL is 9.4% below its average.", False), ("AAPL is 29% of the account.", False), ("The largest is 29% of it.", False),
    ("AAPL is 40% of the account and 30 points behind.", True), ("MSFT lost 12% in a year.", True), ("One lost 12%.", True),
    ("Two of the 3 funds follow the S&P 500.", True), ("All 29 positions are stocks.", True),
    ("It is below its 200-day average.", True), ("AAPL fell 25 percentage points behind.", False)])
def test_only_figures_that_were_given_are_kept(sentence, kept):
    """Review M1: a row number or a count must not vouch for a percentage, nor one holding for another."""
    total = dict(positions=29, cash_pct=5, largest_pct=40)
    sent = dict(summary_of_all=total, holdings=[
        dict(index=0, symbol="AAPL", status="watch", reasons=["9% below its 200-day average."], weight_pct=40, points_1y=-30),
        dict(index=1, symbol="MSFT", status="ok", reasons=[], weight_pct=3, return_1y_pct=-12)])
    summary, _ = portfolio_review.read_answer(dict(summary=sentence, notes=[]), sent)
    assert summary == (sentence if kept else "")


def test_the_model_cannot_change_a_status(market):
    plain = review(market, account(*HELD), Model())
    loud = review(market, account(*HELD, cash=1.0), Model("Sell everything now.", [dict(index=0, note="status: ok")]))
    assert [(row["symbol"], row["status"]) for row in plain["holdings"]] == [(row["symbol"], row["status"]) for row in loud["holdings"]]


def test_notes_belong_to_the_row_they_name(market):
    model = Model(notes=[dict(index=index, note="A word about it.") for index in range(2)])
    found = review(market, account(Holding("AAPL", "stock", 1, 9), Holding("SPY", "stock", 100, 9000)), model)
    assert model.sent[0]["holdings"][0]["symbol"] == "SPY", "the largest first"
    assert {row["symbol"]: bool(row["note"]) for row in found["holdings"]} == {"AAPL": True, "SPY": False}, "SPY is ok"


def test_the_same_question_is_paid_for_once(market):
    model = Model("Good.")
    first, second = review(market, account(*HELD), model), review(market, account(*HELD), model)
    assert len(model.sent) == 1 and first["summary"] == second["summary"] == "Good." and second["ai"]["model"] == "gpt-test"
    review(market, account(HELD[0]), model)
    assert len(model.sent) == 2


@pytest.mark.parametrize("error, code", [
    (TimeoutError(), "timeout"), (ai_router.SpendCapReached("cap"), "spend_cap"), (RuntimeError("sk-secret"), "model_error"),
    (ValueError("x"), "invalid_reply")])
def test_without_the_model_the_check_is_complete(market, error, code):
    failed = Model(error=error)
    found = review(market, account(*HELD), failed)
    assert found["ai"] == dict(model=None, error=code) and found["summary"] == "" and len(found["holdings"]) == 2
    assert "sk-secret" not in json.dumps(found)
    review(market, account(*HELD), failed)
    assert len(failed.sent) == 2, "a failure is not remembered"


@pytest.mark.parametrize("raw", ["no json", "[]", '{"summary": 1, "notes": []}', '{"summary": "x"}',
                                 '{"summary": "x", "notes": [], "status": "ok"}'])
def test_an_answer_in_another_shape_is_refused(raw):
    with pytest.raises(ValueError):
        portfolio_review.read_answer(raw, dict(holdings=[], summary_of_all={}))


def test_a_live_question_never_goes_to_deepseek(http, market, owner, monkeypatch):
    """Not even when the Analyzer were set to it: the router is told that the account is LIVE."""
    asked = []

    async def route(task, attempt, *, environment="paper", **more):
        asked.append((task, environment))
        return ai_router.AIResult(None, ai_router.NONE, None, False, "live_needs_openai", 0.0)
    monkeypatch.setattr(ai_router, "route", route)
    monkeypatch.setattr(analyzer, "_model_configured", lambda: True)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    key = by_hand(market, owner, ("AAPL", "10", "50"))
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    assert http.post("/api/analyze/holdings", json=dict(portfolio_id=book)).json()["ai"]["error"] == "model_error"
    http.cookies.set(auth.COOKIE_NAME, auth.create_session(market, owner)[0])
    answer = http.post("/api/live/analyze/holdings", json=dict(account=key), headers={"X-Bullward-Environment": "live"})
    assert answer.json()["ai"]["error"] == "model_error" and asked == [("analyzer", "paper"), ("analyzer", "live")]


def test_without_a_key_nothing_is_asked(market, monkeypatch):
    monkeypatch.setattr(analyzer, "_model_configured", lambda: False)
    monkeypatch.setattr(analyzer, "ask_openai", None)
    found = asyncio.run(portfolio_review.review(market, account(*HELD), now=NOW))
    assert found["ai"] == dict(model=None, error="no_api_key")


# ---------------------------------------------------------------------------- routes

@pytest.fixture
def http(market, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=market), raising=False)
    monkeypatch.setattr(history, "now_ms", lambda: NOW)
    monkeypatch.setattr(analyzer, "_model_configured", lambda: False)
    auth._failures.clear()
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


def test_the_paper_route_checks_a_portfolio(http, market):
    book = make_book(market)
    trade(market, book, at(date(2026, 12, 8)), "AAPL", 50, 10)
    answer = http.post("/api/analyze/holdings", json=dict(portfolio_id=book))
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    assert [row["symbol"] for row in answer.json()["holdings"]] == ["AAPL"]
    for body, status in ((dict(portfolio_id="nope"), 422), (dict(portfolio_id=book, extra=1), 422), ({}, 422),
                         (dict(portfolio_id=DEFAULT_PROFILE_ID), 404)):
        assert http.post("/api/analyze/holdings", json=body).status_code == status, body
    assert http.post("/api/analyze/holdings", json=dict(portfolio_id=book), headers={"Origin": "https://example.com"}).status_code == 403
    assert http.post("/api/analyze/holdings", json=dict(portfolio_id=book), headers={"X-Bullward-Environment": "live"}).status_code == 409


def test_a_protected_portfolio_is_checked_only_for_its_owner(http, market):
    body = {"display_name": "Owner", "login": "owner-user", "password": "Rudder!Lake7"}
    mine = http.post("/api/auth/sign-up", json=body).json()["account"]["id"]
    [[book]] = rows(market, "SELECT id FROM paper_portfolios WHERE profile_id=?", mine)
    ask = lambda: http.post("/api/analyze/holdings", json=dict(portfolio_id=book)).status_code      # noqa: E731
    assert ask() == 200
    http.post("/api/auth/sign-out")
    assert ask() == 401
    http.post("/api/auth/sign-up", json={**body, "login": "other-user"})
    assert ask() == 403


def test_the_live_routes_read_one_owners_accounts(http, market, owner):
    key = by_hand(market, owner, ("AAPL", "10", "50"), cash="10")
    http.cookies.set(auth.COOKIE_NAME, auth.create_session(market, owner)[0])
    head = {"X-Bullward-Environment": "live"}
    before = rows(market, "SELECT count(*) FROM live_accounts")
    for account_id in (key, "all"):
        shown = http.get(f"/api/live/compare?account={account_id}&range=1M", headers=head).json()
        assert shown["lines"][0]["change"] == pytest.approx(-10 / 110 * 100, abs=1e-3)
        checked = http.post("/api/live/analyze/holdings", json=dict(account=account_id), headers=head).json()
        assert checked["holdings"][0]["symbol"] == "AAPL" and checked["ai"]["error"] == "no_api_key"
    missing = "lv_" + "9" * 32
    assert http.get(f"/api/live/compare?account={missing}", headers=head).status_code == 404
    assert http.post("/api/live/analyze/holdings", json=dict(account=missing), headers=head).status_code == 404
    for query in ("account=x", "range=2Y", "benchmarks=AAPL"):
        assert http.get(f"/api/live/compare?{query}", headers=head).status_code == 422, query
    assert http.get("/api/live/compare", headers={"X-Bullward-Environment": "paper"}).status_code == 409
    assert rows(market, "SELECT count(*) FROM live_accounts") == before
