"""Prompt 93D: Guided Investing engine and routes. Offline, temp databases, stored trades seeded with real inserts."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend import auth, database, guided_investing as guided, guided_routes, observations, workspace

OPEN = datetime(2026, 12, 23, 15, 0, tzinfo=UTC)     # Wednesday 10:00 ET, a regular session
PRICES = {"VTI": "300", "VXUS": "60", "BND": "75", "SGOV": "100"}
PASSWORD = "Rudder!Lake7"


def seed_trades(db, at=OPEN, **changes):
    for symbol, price in {**PRICES, **changes}.items():
        if price is not None:
            observations.record_observation(
                db, {"id": symbol, "time": int(at.timestamp() * 1000), "price": float(price)}, at)


def make_owner(db, login="owner-user", cash="10000"):
    profile = auth.create_account(db, auth.SignUp(display_name=login, login=login, password=PASSWORD))["id"]
    book = workspace.create_portfolio(db, profile, workspace.PortfolioSettings(name="Index"),
                                      starting_cash=Decimal(cash))["id"]
    return profile, book


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "guided.sqlite3"
    database.migrate_database(path)
    return path


@pytest.fixture
def owned(db):
    profile, book = make_owner(db)
    seed_trades(db)
    return profile, book


def query(db, sql, *args):
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, args)]


def run(db, sql, *args):
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(sql, args)


def cash_of(db, book):
    return Decimal(query(db, "SELECT cash FROM paper_accounts WHERE id=?", book)[0]["cash"])


def shares_of(db, book):
    with guided._reader(db) as connection:
        return guided._holdings(connection, book)[0]


def ledger(db, book):
    """Everything a trade can change."""
    return (cash_of(db, book), shares_of(db, book),
            query(db, "SELECT * FROM paper_orders WHERE account_id=?", book),
            query(db, "SELECT * FROM paper_fills"), query(db, "SELECT * FROM paper_pnl WHERE account_id=?", book))


def plan_for(db, owned, tier="moderate", **options):
    profile, book = owned
    return guided.create_or_update_plan(db, book=book, profile_id=profile, tier=tier, **options)


def review(db, plan, prices=PRICES, at=OPEN, **options):
    return guided.build_rebalance_proposal(db, plan_id=plan["id"], prices_by_symbol=prices, as_of_utc=at, **options)


def apply(db, proposal, prices=PRICES, at=OPEN):
    return guided.execute_proposal(db, proposal_id=proposal["id"], prices_by_symbol=prices, as_of_utc=at)


def funded(db, owned, **options):
    plan = plan_for(db, owned, **options)
    apply(db, review(db, plan))
    return plan


# ---------------------------------------------------------------- pure math

def test_every_tier_sums_to_100_and_holds_only_the_four_funds():
    expected = {"conservative": (30, 10, 45, 15), "moderate": (45, 15, 30, 10),
                "growth": (60, 20, 15, 5), "aggressive": (70, 25, 5, 0)}
    assert set(guided.GUIDED_TIERS) == set(expected)
    for name, weights in expected.items():
        targets = guided.GUIDED_TIERS[name]["targets"]
        assert tuple(targets[s] for s in guided.GUIDED_SYMBOLS) == weights
        assert sum(targets.values()) == 100 and set(targets) == set(guided.GUIDED_SYMBOLS)


def test_drift_is_signed_and_the_band_is_inclusive():
    targets = guided.GUIDED_TIERS["moderate"]["targets"]
    held = {"VTI": 50, "VXUS": 15, "BND": 25, "SGOV": 10}
    drift = guided.compute_drift(held, dict.fromkeys(guided.GUIDED_SYMBOLS, "1"), 0, targets)
    assert drift["positions"]["VTI"]["drift_pct"] == 5.0 and drift["positions"]["BND"]["drift_pct"] == -5.0
    assert drift["max_abs_drift_pct"] == 5.0 and drift["breach"] is True
    assert guided.compute_drift(held, dict.fromkeys(guided.GUIDED_SYMBOLS, "1"), 0, targets,
                                drift_band_pct=5.5)["breach"] is False
    with pytest.raises(ValueError, match="No price for VTI"):
        guided.compute_drift({}, {"VXUS": 60, "BND": 75, "SGOV": 100}, 100, targets)


def step(held, cash, days_ago=None, **options):
    last = None if days_ago is None else OPEN - timedelta(days=days_ago)
    return guided.evaluate_guided_step(OPEN, held, PRICES, cash, last_rebalanced_at=last, **options)


def test_initial_funding_buys_whole_shares_without_overspending():
    result = step({}, "10000")
    assert result["trigger"] == "quarterly" and all(t["side"] == "buy" for t in result["trades"])
    assert all(type(t["quantity"]) is int and t["quantity"] > 0 for t in result["trades"])
    spent = sum(Decimal(t["estimated_value"]) for t in result["trades"])
    assert spent <= 10000 and Decimal(result["cash_after"]) == 10000 - spent
    assert Decimal(result["cash_after"]) < 300


def test_cash_deployment_only_buys_and_takes_the_most_underweight_first():
    # VTI is far over target, BND far under.
    held = {"VTI": 20, "VXUS": 25, "BND": 20, "SGOV": 10}
    result = step(held, "400", days_ago=1, cash_only=True)
    assert result["trigger"] == "cash_deployment"
    assert [(t["symbol"], t["side"], t["quantity"]) for t in result["trades"]] == [("BND", "buy", 5)]
    assert Decimal(result["cash_after"]) >= 0
    assert step(held, "400", days_ago=1, cash_only=True, auto_deploy_cash=False)["trades"] == []


def test_without_a_breach_cash_is_deployed_and_nothing_is_sold():
    held = {"VTI": 15, "VXUS": 25, "BND": 40, "SGOV": 10}     # on target at these prices
    result = step(held, "200", days_ago=1)
    assert not result["drift"]["breach"] and result["trigger"] == "cash_deployment"
    assert all(t["side"] == "buy" for t in result["trades"])
    assert step(held, "0", days_ago=1)["needs_action"] is False


def test_drift_breach_sells_before_it_buys():
    result = step({"VTI": 25, "VXUS": 25, "BND": 20, "SGOV": 10}, "0", days_ago=1)
    assert result["trigger"] == "drift_band"
    sides = [t["side"] for t in result["trades"]]
    assert sides == sorted(sides, key=lambda side: side != "sell") and "sell" in sides and "buy" in sides
    assert Decimal(result["cash_after"]) >= 0 and min(result["holdings_after"].values()) >= 0


def test_a_zero_target_fund_is_sold_out_on_a_breach():
    result = step({"SGOV": 100}, "0", days_ago=1, tier="aggressive")
    assert result["trades"][0] == {**result["trades"][0], "symbol": "SGOV", "side": "sell", "quantity": 100}
    assert result["holdings_after"]["SGOV"] == 0


@pytest.mark.parametrize("cadence, days", [("quarterly", 90), ("semiannual", 182), ("annual", 365)])
def test_calendar_cadence_rebalances_inside_the_band_only_when_due(cadence, days):
    held = {"VTI": 16, "VXUS": 25, "BND": 36, "SGOV": 10}     # about 3 points off, inside 5
    early = step(held, "0", days_ago=days - 1, rebalance_cadence=cadence)
    assert not early["drift"]["breach"] and early["trades"] == [] and early["rebalance_due"] is False
    due = step(held, "0", days_ago=days, rebalance_cadence=cadence)
    assert due["trigger"] == cadence and [t["side"] for t in due["trades"]][0] == "sell"
    assert step(held, "0", days_ago=4000, rebalance_cadence="drift_only")["trades"] == []


# ---------------------------------------------------------------- plans

def test_one_current_plan_per_portfolio(db, owned):
    profile, book = owned
    first = plan_for(db, owned)
    edited = plan_for(db, owned, drift_band_pct=10, auto_deploy_cash=False)
    assert edited["id"] == first["id"] and edited["drift_band_pct"] == 10 and edited["auto_deploy_cash"] is False
    changed = plan_for(db, owned, tier="growth")
    assert changed["id"] != first["id"] and changed["targets"]["VTI"] == 60
    assert [r["status"] for r in query(db, "SELECT status FROM guided_plans ORDER BY rowid")] == ["archived", "active"]
    assert guided.pause_plan(db, book)["status"] == "paused"
    with pytest.raises(ValueError, match="not active"):
        review(db, changed)
    assert plan_for(db, owned, tier="growth")["status"] == "active"


@pytest.mark.parametrize("options", [{"drift_band_pct": 0.4}, {"drift_band_pct": 25.1}, {"drift_band_pct": True},
                                     {"rebalance_cadence": "monthly"}, {"tier": "balanced"}])
def test_plan_settings_are_bounded(db, owned, options):
    with pytest.raises(ValueError):
        plan_for(db, owned, **options)


def test_plan_refuses_other_profiles_and_unknown_books(db, owned):
    profile, book = owned
    other, _ = make_owner(db, "other-user")
    with pytest.raises(ValueError, match="different profile"):
        guided.create_or_update_plan(db, book=book, profile_id=other, tier="moderate")
    with pytest.raises(guided.GuidedNotFound):
        guided.create_or_update_plan(db, book="missing", profile_id=profile, tier="moderate")


def test_live_account_ids_are_refused_everywhere(db, owned):
    profile, _ = owned
    live = "lv_" + "a" * 32
    for call in (lambda: guided.create_or_update_plan(db, book=live, profile_id=profile, tier="moderate"),
                 lambda: guided.pause_plan(db, live), lambda: guided.plan_overview(db, live, as_of_utc=OPEN),
                 lambda: guided.record_and_credit_distribution(
                     db, book=live, symbol="BND", kind="dividend", pay_date="2026-12-01", amount_per_share="0.2")):
        with pytest.raises(guided.GuidedLiveBlocked):
            call()


def test_webull_linked_and_automated_books_are_refused(db, owned):
    profile, book = owned
    plan = plan_for(db, owned)
    proposal = review(db, plan)
    run(db, "INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window, long_window, "
            "started_at, enabled, test_mode) VALUES ('r1', ?, 'SPY', '1m', 'sma', 5, 20, ?, 1, 0)",
        book, OPEN.isoformat())
    before = ledger(db, book)
    for call in (lambda: plan_for(db, owned), lambda: review(db, plan), lambda: apply(db, proposal),
                 lambda: distribute(db, book)):
        with pytest.raises(ValueError, match="automation"):
            call()
    assert ledger(db, book) == before
    run(db, "UPDATE paper_automation_runs SET enabled=0")
    run(db, "INSERT INTO sandbox_book VALUES (?, 'fp', '{}')", book)
    with pytest.raises(ValueError, match="Webull"):
        apply(db, proposal)
    assert ledger(db, book) == before


# ---------------------------------------------------------------- execution

def test_execution_writes_the_paper_ledger_with_friction(db, owned):
    _, book = owned
    plan = plan_for(db, owned)
    proposal = review(db, plan)
    result = apply(db, proposal)
    orders = query(db, "SELECT o.*, f.price, f.observation_id FROM paper_orders o JOIN paper_fills f "
                       "ON f.order_id=o.id WHERE o.account_id=? ORDER BY o.id", book)
    assert len(orders) == len(proposal["trades"]) == len(result["orders"])
    # Plain market orders: no stop or limit, and no managed position that could carry one.
    assert all(o["status"] == "filled" and o["order_type"] == "market" and o["trigger_price"] is None for o in orders)
    assert query(db, "SELECT * FROM automation_positions") == []
    spent = 0
    for order in orders:
        price = Decimal(order["price"])
        assert price == Decimal(PRICES[order["symbol"]]) + Decimal(str(round(
            guided.costs.fill_friction(order["symbol"], float(PRICES[order["symbol"]])), 6)))
        stored = query(db, "SELECT ticker FROM observations WHERE id=?", order["observation_id"])
        assert stored == [{"ticker": order["symbol"]}]
        spent += price * order["quantity"]
    assert cash_of(db, book) == 10000 - spent >= 0
    assert Decimal(result["cash"]) == cash_of(db, book) == Decimal(proposal["drift"]["cash_after"])
    assert shares_of(db, book) == proposal["drift"]["holdings_after"]
    assert len(query(db, "SELECT * FROM paper_pnl WHERE account_id=?", book)) == len(orders)
    assert guided.get_plan(db, book)["last_rebalanced_at"] == guided.paper.stamp(OPEN)
    assert query(db, "SELECT status FROM guided_rebalance_proposals") == [{"status": "executed"}]


def test_drift_rebalance_fills_sells_first_and_keeps_average_cost(db, owned):
    _, book = owned
    plan = funded(db, owned)
    later = OPEN + timedelta(minutes=30)
    moved = {**PRICES, "VTI": "400"}
    seed_trades(db, later, VTI="400")
    before_cash, held = cash_of(db, book), shares_of(db, book)
    proposal = review(db, plan, moved, later)
    assert proposal["trigger_reason"] == "drift_band"
    result = apply(db, proposal, moved, later)
    sides = [o["side"] for o in result["orders"]]
    assert sides[0] == "sell" and sides == sorted(sides, key=lambda side: side != "sell")
    flow = sum(Decimal(o["price"]) * o["quantity"] * (1 if o["side"] == "sell" else -1) for o in result["orders"])
    assert cash_of(db, book) == before_cash + flow >= 0
    sold = next(o for o in result["orders"] if o["symbol"] == "VTI")
    assert shares_of(db, book)["VTI"] == held["VTI"] - sold["quantity"]
    realized = Decimal(query(db, "SELECT realized FROM paper_accounts WHERE id=?", book)[0]["realized"])
    assert realized > 0


def test_cash_deployment_does_not_reset_the_rebalance_clock(db, owned):
    _, book = owned
    plan = funded(db, owned)
    later = OPEN + timedelta(minutes=5)
    run(db, "UPDATE paper_accounts SET cash=? WHERE id=?", str(cash_of(db, book) + 1000), book)
    proposal = review(db, plan, at=later, cash_only=True)
    assert proposal["trigger_reason"] == "cash_deployment"
    apply(db, proposal, at=later)
    assert guided.get_plan(db, book)["last_rebalanced_at"] == guided.paper.stamp(OPEN)


def test_applying_twice_never_trades_twice(db, owned):
    _, book = owned
    proposal = review(db, plan_for(db, owned))
    apply(db, proposal)
    before = ledger(db, book)
    with pytest.raises(ValueError, match="already applied"):
        apply(db, proposal)
    assert ledger(db, book) == before


def test_only_the_newest_review_can_be_applied(db, owned):
    plan = plan_for(db, owned)
    old, new = review(db, plan), review(db, plan)
    with pytest.raises(ValueError, match="replaced"):
        apply(db, old)
    plan_for(db, owned, drift_band_pct=8)
    with pytest.raises(ValueError, match="replaced"):
        apply(db, new)
    assert query(db, "SELECT * FROM paper_orders") == []


def test_holdings_change_after_review_refuses(db, owned):
    _, book = owned
    proposal = review(db, plan_for(db, owned))
    run(db, "INSERT INTO paper_positions VALUES (?, 'VTI', 1, '300')", book)
    with pytest.raises(ValueError, match="Holdings changed"):
        apply(db, proposal)
    assert query(db, "SELECT * FROM paper_orders") == []


@pytest.mark.parametrize("seeded, at", [
    ({"BND": None}, OPEN),                                          # no stored trade at all
    ({}, OPEN + timedelta(minutes=16)),                             # too old
    ({}, OPEN + timedelta(days=1)),                                 # an earlier session
    ({}, datetime(2026, 12, 23, 23, 0, tzinfo=UTC)),                # market closed
])
def test_without_a_qualifying_trade_nothing_is_traded(db, seeded, at):
    owned = make_owner(db)
    seed_trades(db, **seeded)
    proposal = review(db, plan_for(db, owned))
    before = ledger(db, owned[1])
    with pytest.raises(ValueError, match="Nothing was traded"):
        apply(db, proposal, at=at)
    assert ledger(db, owned[1]) == before
    assert query(db, "SELECT status FROM guided_rebalance_proposals") == [{"status": "proposed"}]


def test_a_price_move_over_one_percent_refuses_everything(db, owned):
    proposal = review(db, plan_for(db, owned))
    later = OPEN + timedelta(minutes=1)
    seed_trades(db, later, VTI="303.5")
    with pytest.raises(ValueError, match="VTI moved more than 1%"):
        apply(db, proposal, {**PRICES, "VTI": "303.5"}, later)
    with pytest.raises(ValueError, match="no reviewed price"):
        apply(db, proposal, {"VTI": "300"}, later)
    assert query(db, "SELECT * FROM paper_orders") == []


def test_a_rejected_later_order_rolls_back_the_earlier_fills(db, owned):
    _, book = owned
    plan = funded(db, owned)
    later = OPEN + timedelta(minutes=5)
    moved = {**PRICES, "VTI": "400"}
    seed_trades(db, later, VTI="400")
    proposal = review(db, plan, moved, later)
    assert {t["side"] for t in proposal["trades"]} == {"sell", "buy"}
    # Cash vanishes after the review, and the stored plan now asks for far more buying than the sells raise.
    run(db, "UPDATE paper_accounts SET cash='0' WHERE id=?", book)
    run(db, "UPDATE guided_rebalance_proposals SET trades_json=json_set(trades_json, '$[#-1].quantity', 1000) "
            "WHERE id=?", proposal["id"])
    before = ledger(db, book)
    with pytest.raises(ValueError, match="Insufficient cash.*Nothing was traded"):
        apply(db, proposal, moved, later)
    assert ledger(db, book) == before


# ---------------------------------------------------------------- distributions

def distribute(db, book, **changes):
    entry = {"symbol": "BND", "kind": "dividend", "pay_date": "2026-12-22", "amount_per_share": "0.215",
             "credited_at": OPEN, **changes}
    return guided.record_and_credit_distribution(db, book=book, **entry)


def test_distribution_is_credited_exactly_once(db, owned):
    _, book = owned
    funded(db, owned)
    held, before = shares_of(db, book)["BND"], cash_of(db, book)
    first = distribute(db, book)
    assert first["created"] is True and first["shares"] == held
    assert cash_of(db, book) == before + held * Decimal("0.215")
    again = distribute(db, book)
    assert again["created"] is False and again["id"] == first["id"]
    assert cash_of(db, book) == before + held * Decimal("0.215")
    with pytest.raises(ValueError, match="different amount"):
        distribute(db, book, amount_per_share="0.3")
    assert len(guided.list_distributions(db, book)) == 1
    distribute(db, book, kind="yield")
    assert len(guided.list_distributions(db, book)) == 2


def test_distribution_ignores_shares_bought_on_or_after_the_ex_date(db, owned):
    _, book = owned
    funded(db, owned)
    run(db, "UPDATE paper_fills SET executed_at='2026-12-21T15:00:00.000000+00:00'")
    with pytest.raises(ValueError, match="no BND shares"):
        distribute(db, book, ex_date="2026-12-21")
    held = shares_of(db, book)["BND"]
    assert distribute(db, book, ex_date="2026-12-22")["shares"] == held


@pytest.mark.parametrize("changes", [{"symbol": "AAPL"}, {"kind": "coupon"}, {"amount_per_share": "0"},
                                     {"amount_per_share": "nan"}, {"pay_date": "2026-12-28"},
                                     {"ex_date": "2026-12-23"}])
def test_bad_distributions_are_refused(db, owned, changes):
    _, book = owned
    funded(db, owned)
    before = cash_of(db, book)
    with pytest.raises(ValueError):
        distribute(db, book, **changes)
    assert cash_of(db, book) == before


# ---------------------------------------------------------------- feed helper

def test_watch_symbols_follow_active_plans(db, owned):
    _, book = owned
    assert guided.guided_watch_symbols(db) == set()
    plan_for(db, owned)
    assert guided.guided_watch_symbols(db) == set(guided.GUIDED_SYMBOLS)
    guided.pause_plan(db, book)
    assert guided.guided_watch_symbols(db) == set()


# ---------------------------------------------------------------- routes

@pytest.fixture
def app(db, monkeypatch):
    monkeypatch.setattr(guided, "_now", lambda: OPEN)
    application = FastAPI()
    application.include_router(guided_routes.router)
    application.state.feed = SimpleNamespace(db_path=db)
    return application


def client(app, db=None, profile=None):
    http = TestClient(app, base_url="http://127.0.0.1:8001")
    if profile:
        http.cookies.set(auth.COOKIE_NAME, auth.create_session(db, profile)[0])
    return http


def requests_for(book, proposal_id):
    return [("GET", f"/api/guided/plan/{book}", None),
            ("PUT", f"/api/guided/plan/{book}", {"tier": "moderate"}),
            ("POST", f"/api/guided/plan/{book}/pause", None),
            ("POST", f"/api/guided/plan/{book}/propose", None),
            ("POST", f"/api/guided/proposals/{proposal_id}/execute", None),
            ("POST", f"/api/guided/distributions/{book}",
             {"symbol": "BND", "kind": "dividend", "pay_date": "2026-12-22", "amount_per_share": "0.2"})]


def test_overview_check_follows_the_plan_through_its_states(db, owned):
    _, book = owned

    def check(at=OPEN):
        return guided.plan_overview(db, book, as_of_utc=at)["check"]

    assert check() is None                                                   # no plan yet
    plan = plan_for(db, owned)
    first = check()
    assert first["state"] == "not_funded" and first["needs_action"] and Decimal(first["buy_total"]) > 9000
    assert first["next_rebalance_on"] is None
    apply(db, review(db, plan))
    settled = check()
    assert (settled["state"], settled["needs_action"], settled["trigger"]) == ("on_target", False, None)
    assert settled["next_rebalance_on"] == "2027-03-23"                      # 90 days after December 23

    run(db, "UPDATE paper_accounts SET cash=? WHERE id=?", str(cash_of(db, book) + 500), book)
    cash = check()
    assert (cash["state"], cash["trigger"]) == ("cash_ready", "cash_deployment") and Decimal(cash["buy_total"]) > 0
    later = OPEN + timedelta(minutes=30)
    seed_trades(db, later, VTI="400")
    moved = check(later)
    assert (moved["state"], moved["trigger"]) == ("rebalance", "drift_band")
    guided.pause_plan(db, book)
    assert check(later)["state"] == "paused" and check(later)["needs_action"] is False


@pytest.mark.parametrize("vti", ["300", "303", "330", "400"])
@pytest.mark.parametrize("days", [0, 89, 90])
@pytest.mark.parametrize("options", [{}, {"rebalance_cadence": "drift_only"}, {"auto_deploy_cash": False}])
def test_overview_check_agrees_with_the_review(db, owned, vti, days, options):
    _, book = owned
    plan = funded(db, owned, **options)
    at = OPEN + timedelta(days=days, minutes=30)
    seed_trades(db, at, VTI=vti)
    check = guided.plan_overview(db, book, as_of_utc=at)["check"]
    proposal = review(db, plan, {**PRICES, "VTI": vti}, at)
    assert (check["needs_action"], check["trigger"]) == (proposal["needs_action"], proposal["trigger_reason"])
    assert check["state"] == {None: "on_target", "cash_deployment": "cash_ready"}.get(check["trigger"], "rebalance")
    saved = guided.get_plan(db, book)
    step = guided.evaluate_guided_step(at, shares_of(db, book), {**PRICES, "VTI": vti}, cash_of(db, book), tier="moderate",
                                       last_rebalanced_at=saved["last_rebalanced_at"], rebalance_cadence=saved["rebalance_cadence"],
                                       auto_deploy_cash=saved["auto_deploy_cash"])
    assert check["rebalance_due"] is step["rebalance_due"] is (days == 90 and "rebalance_cadence" not in options)
    assert guided.plan_overview(db, book, as_of_utc=at)["check"]["open_review"] == proposal["id"]


@pytest.mark.parametrize("held, cash", [({"VTI": 2, "VXUS": 2, "BND": 3}, "55"), ({"VTI": 1}, "0")])
def test_a_fund_past_its_limit_without_a_whole_share_trade_is_not_on_target(db, held, cash):
    profile, book = make_owner(db, cash=cash)
    seed_trades(db)
    for symbol, shares in held.items():
        run(db, "INSERT INTO paper_positions VALUES (?, ?, ?, ?)", book, symbol, shares, PRICES[symbol])
    plan = guided.create_or_update_plan(db, book=book, profile_id=profile, tier="moderate")
    seen = guided.plan_overview(db, book, as_of_utc=OPEN)
    assert seen["drift"]["breach"] is True and seen["check"]["state"] == "no_trade"
    assert seen["check"]["needs_action"] is False and review(db, plan)["trades"] == []


def test_an_overdue_plan_says_so_while_a_price_is_missing(db, owned):
    _, book = owned
    funded(db, owned)
    run(db, "DELETE FROM observations WHERE ticker='BND'")
    check = guided.plan_overview(db, book, as_of_utc=OPEN + timedelta(days=89))["check"]
    assert (check["state"], check["rebalance_due"]) == ("no_price", False)
    check = guided.plan_overview(db, book, as_of_utc=OPEN + timedelta(days=90))["check"]
    assert (check["state"], check["rebalance_due"], check["next_rebalance_on"]) == ("no_price", True, "2027-03-23")


@pytest.mark.parametrize("vti", ["296.99", "297", "300", "303", "303.01"])
def test_an_open_review_is_offered_exactly_while_it_can_be_applied(db, owned, vti):
    _, book = owned
    proposal = review(db, plan_for(db, owned))
    later = OPEN + timedelta(minutes=5)
    seed_trades(db, later, VTI=vti)
    offered = guided.plan_overview(db, book, as_of_utc=later)["check"]["open_review"]
    try:
        apply(db, proposal, {**PRICES, "VTI": vti}, later)
        applied = proposal["id"]
    except ValueError as refused:
        assert "moved more than 1%" in str(refused)
        applied = None
    assert offered == applied == (proposal["id"] if vti in ("297", "300", "303") else None)
    assert guided.plan_overview(db, book, as_of_utc=later)["check"]["open_review"] is None or applied is None


def test_an_outdated_review_is_not_offered(db, owned):
    _, book = owned

    def offered(at=OPEN):
        return guided.plan_overview(db, book, as_of_utc=at)["check"]["open_review"]

    plan = funded(db, owned)
    before = cash_of(db, book)
    run(db, "UPDATE paper_accounts SET cash=? WHERE id=?", str(before + 400), book)
    purchase = review(db, plan)
    assert purchase["trigger_reason"] == "cash_deployment" and offered() == purchase["id"]
    run(db, "UPDATE paper_accounts SET cash=? WHERE id=?", str(before + 500), book)
    assert offered() is None                                                 # more cash than the review spends
    run(db, "UPDATE paper_accounts SET cash=? WHERE id=?", str(before + 400) + "0", book)
    assert offered() == purchase["id"]                                       # the same amount, written differently
    run(db, "UPDATE paper_positions SET shares=shares+1 WHERE account_id=? AND symbol='SGOV'", book)
    assert offered() is None                                                 # other holdings
    run(db, "UPDATE paper_positions SET shares=shares-1 WHERE account_id=? AND symbol='SGOV'", book)
    assert offered(OPEN + timedelta(days=90)) is None                        # the scheduled rebalance is due now
    assert offered() == purchase["id"]
    guided.pause_plan(db, book)
    assert offered() is None


def test_overview_check_waits_for_prices_and_stores_nothing(db):
    profile, book = make_owner(db)
    guided.create_or_update_plan(db, book=book, profile_id=profile, tier="growth", rebalance_cadence="drift_only")
    seen = guided.plan_overview(db, book, as_of_utc=OPEN)
    assert seen["check"]["state"] == "no_price" and seen["check"]["next_rebalance_on"] is None
    seed_trades(db)
    assert guided.plan_overview(db, book, as_of_utc=OPEN)["check"]["state"] == "not_funded"
    assert query(db, "SELECT * FROM guided_rebalance_proposals") == []


def test_routes_run_the_whole_flow_for_the_owner(app, db, owned):
    profile, book = owned
    http = client(app, db, profile)
    tiers = client(app).get("/api/guided/tiers").json()
    assert [t["id"] for t in tiers["tiers"]] == ["conservative", "moderate", "growth", "aggressive"]
    assert http.put(f"/api/guided/plan/{book}", json={"tier": "moderate"}).status_code == 200
    proposal = http.post(f"/api/guided/plan/{book}/propose").json()
    assert proposal["status"] == "proposed" and proposal["trades"]
    applied = http.post(f"/api/guided/proposals/{proposal['id']}/execute")
    assert applied.status_code == 200 and applied.json()["status"] == "executed"
    assert http.post(f"/api/guided/proposals/{proposal['id']}/execute").status_code == 409
    paid = requests_for(book, proposal["id"])[-1][2]
    assert http.post(f"/api/guided/distributions/{book}", json=paid).json()["created"] is True
    assert http.post(f"/api/guided/distributions/{book}", json=paid).json()["created"] is False
    seen = http.get(f"/api/guided/plan/{book}").json()
    assert seen["plan"]["tier"] == "moderate" and seen["drift"]["breach"] is False
    assert seen["proposals"][0]["status"] == "executed" and len(seen["distributions"]) == 1
    assert http.post(f"/api/guided/plan/{book}/pause").json()["status"] == "paused"
    assert http.post(f"/api/guided/plan/{book}/propose").status_code == 409


def test_routes_refuse_signed_out_and_other_accounts(app, db, owned):
    profile, book = owned
    proposal = review(db, plan_for(db, owned))
    other, _ = make_owner(db, "other-user")
    before = ledger(db, book), query(db, "SELECT * FROM guided_plans"), query(db, "SELECT * FROM distributions")
    for who, status in ((client(app), 401), (client(app, db, other), 403)):
        for method, url, body in requests_for(book, proposal["id"]):
            assert who.request(method, url, json=body).status_code == status, (method, url)
    assert before == (ledger(db, book), query(db, "SELECT * FROM guided_plans"),
                      query(db, "SELECT * FROM distributions"))


def test_routes_refuse_live_unknown_and_foreign_origin(app, db, owned):
    profile, book = owned
    http = client(app, db, profile)
    for method, url, body in requests_for("lv_" + "b" * 32, "unknown"):
        expected = 404 if "proposals" in url else 422
        assert http.request(method, url, json=body).status_code == expected, (method, url)
    proposal = review(db, plan_for(db, owned))
    for method, url, body in requests_for(book, proposal["id"]):
        assert http.request(method, url, json=body,
                            headers={"X-Bullward-Environment": "live"}).status_code == 403, (method, url)
        assert http.request(method, url, json=body,
                            headers={"Origin": "https://example.com"}).status_code == 403, (method, url)
    for method, url, body in requests_for("00000000-0000-0000-0000-000000000000", "unknown"):
        assert http.request(method, url, json=body).status_code == 404, (method, url)
    assert query(db, "SELECT * FROM paper_orders") == []


def test_routes_validate_bodies_and_take_no_client_prices(app, db, owned):
    profile, book = owned
    http = client(app, db, profile)
    url = f"/api/guided/plan/{book}"
    assert http.put(url, json={"tier": "moderate", "drift_band_pct": 30}).status_code == 422
    assert http.put(url, json={"tier": "moderate", "profile_id": "x"}).status_code == 422
    assert http.put(url, json={"tier": "moderate"}).status_code == 200
    assert http.post(url + "/propose", json={"prices": {"VTI": 1}}).status_code == 422


def test_no_model_calls():
    for module in (guided, guided_routes):
        source = open(module.__file__, encoding="utf-8").read()
        assert not any(name in source for name in ("ai_router", "openai", "deepseek", "gemini"))


def test_active_guided_plan_blocks_starting_paper_automation_until_paused(db, owned, monkeypatch):
    from backend import paper_automation as pa
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    _, book = owned
    plan_for(db, owned)
    with pytest.raises(ValueError, match="Pause this portfolio's Guided Investing plan"):
        pa.start_automation(db, pa.AutomationStart(
            book=book, symbol="SPY", horizon="swing", interval="1d", allow_overnight=True))
    guided.pause_plan(db, book)
    started = pa.start_automation(db, pa.AutomationStart(
        book=book, symbol="SPY", horizon="swing", interval="1d", allow_overnight=True))
    assert started["run"]["enabled"]


def test_credited_distribution_reconciles_workspace_compare_and_decisions(db, owned):
    from backend import compare, decisions, workspace
    _, book = owned
    funded(db, owned)
    # Pin fill timestamps to OPEN so fills, distribution, and next-day marks follow a deterministic timeline.
    run(db, "UPDATE paper_fills SET executed_at = ?", OPEN.isoformat())
    credited = OPEN + timedelta(minutes=5)
    dist = distribute(db, book, credited_at=credited)
    expected_cash = cash_of(db, book)
    # 1. decisions snapshot cash includes the distribution after the latest fill
    with guided._reader(db) as con:
        snap = decisions._historical_account(con, "BND", book, (credited + timedelta(minutes=5)).isoformat(), 10**9, 10**9)
        assert Decimal(snap["cash"]) == expected_cash
        row = con.execute(
            """SELECT p.*, a.cash, a.shares, a.cost_basis
               FROM paper_portfolios p JOIN paper_accounts a ON a.id = p.id WHERE p.id = ?""",
            (book,),
        ).fetchone()
        # 2. compare._complete reconciles replayed cash + shares with actual account cash
        events, _ = compare._events(con, row, [int(OPEN.timestamp() * 1000) - 86_400_000,
                                               int(OPEN.timestamp() * 1000) + 86_400_000])
        assert compare._complete(con, book, events) is True
        # 3. workspace._portfolio_balances includes past distribution in next-day baseline (zero phantom day gain)
        next_day = OPEN + timedelta(days=1)
        bal = workspace._portfolio_balances(con, row, lambda sym: (Decimal(PRICES[sym]), OPEN),
                                            next_day, price_reference=next_day)
        assert Decimal(bal["day_change"]) == Decimal("0")
        assert Decimal(bal["gain_loss"]) >= Decimal(str(dist["total_amount"])) - Decimal("200")


def test_workspace_exposes_guided_plan_state(db, owned):
    profile, book = owned
    before = workspace.workspace(db, profile_id=profile, account_id=profile)
    row = next(p for p in before["portfolios"] if p["id"] == book)
    assert row["guided_plan"] is None
    plan_for(db, owned, tier="moderate")
    # Switching tiers archives the old row; workspace must ignore archived rows and report the active plan.
    plan_for(db, owned, tier="growth")
    after = workspace.workspace(db, profile_id=profile, account_id=profile)
    row = next(p for p in after["portfolios"] if p["id"] == book)
    assert row["guided_plan"]["tier"] == "growth" and row["guided_plan"]["status"] == "active"
    guided.pause_plan(db, book)
    paused = workspace.workspace(db, profile_id=profile, account_id=profile)
    row = next(p for p in paused["portfolios"] if p["id"] == book)
    assert row["guided_plan"]["status"] == "paused"


def test_run_handoff_preserves_mode_and_multi_sleeve_opt_in(db, owned, monkeypatch):
    from backend import paper_automation as pa, run_handoff
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    _, book = owned
    pa.start_automation(db, pa.AutomationStart(
        book=book, horizon="multi_sleeve", symbol="SPY", multi_day_options_sleeve=True,
    ))
    with guided._reader(db) as con:
        restored = run_handoff.settings(con, book)
    assert restored["horizon"] == "multi_sleeve"
    assert restored["automation_mode"] == "active"
    assert restored["legacy_mode"] is False
    assert restored["multi_day_options_sleeve"] is True


def test_selection_preview_accepts_37_symbols_and_respects_active_mode(db, owned):
    from backend import selection_routes, universe
    profile, book = owned
    app = FastAPI()
    app.include_router(selection_routes.router)
    app.state.feed = SimpleNamespace(db_path=db)
    http = client(app, db, profile)
    resp = http.post("/api/automation/selection/preview", json={
        "book": book,
        "symbols": list(universe.CURATED_SYMBOLS),
        "horizon": "auto",
        "horizon_mode": "auto",
        "automation_mode": "active",
        "allow_overnight": True,
        "interval": "15m",
        "ai": False,
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["items"]) == len(universe.CURATED_SYMBOLS)
    assert all(item["horizon"] == "swing" for item in body["items"])
    # Omitting automation_mode preserves Legacy multi-horizon preview semantics (e.g. intraday when allow_overnight=False).
    legacy_resp = http.post("/api/automation/selection/preview", json={
        "book": book, "symbols": ["SPY"], "horizon": "auto", "horizon_mode": "auto",
        "allow_overnight": False, "interval": "15m", "ai": False,
    })
    assert legacy_resp.status_code == 200
    assert legacy_resp.json()["items"][0]["horizon"] in ("intraday", "scalp")


def test_require_empty_blocks_concurrent_run_replacement(db, owned, monkeypatch):
    from backend import paper_automation as pa
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    _, book = owned
    first = pa.start_automation(db, pa.AutomationStart(
        book=book, symbol="SPY", horizon="intraday", interval="15m", legacy_mode=True,
    ))
    with pytest.raises(ValueError, match="Stop the current automation before starting a new run"):
        pa.start_automation(db, pa.AutomationStart(
            book=book, horizon="multi_sleeve", symbol="SPY", require_empty=True,
        ))
    pa.stop_automation(db, first["run"]["id"])
    second = pa.start_automation(db, pa.AutomationStart(
        book=book, horizon="multi_sleeve", symbol="SPY", require_empty=True,
    ))
    assert second["run"]["enabled"] and second["horizon"] == "multi_sleeve"
