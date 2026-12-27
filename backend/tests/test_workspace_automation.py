"""Account-scoped automation summaries use the standing lifecycle."""
from datetime import UTC, datetime
from unittest.mock import patch

from backend import paper_automation as pa, run_pause, standing, workspace
from backend.tests.test_auth_accounts import account_db, http  # noqa: F401


def test_lifecycle_counts_cover_only_the_selected_account(http, account_db):
    owner = http.post("/api/auth/sign-up", json={"display_name": "Automation owner", "login": "automation-owner",
                                               "password": "Rudder!Lake7"}).json()["account"]["id"]
    portfolios = [workspace.create_portfolio(account_db, owner, workspace.PortfolioSettings(name=name))["id"]
                  for name in ("One", "Two")]
    runs = [pa.start_automation(account_db, pa.AutomationStart(legacy_mode=True, book=book, mode="sma", symbol="SPY",
                                                               symbols=["SPY", "MSFT"]))["run"]["id"]
            for book in portfolios]
    other = pa.start_automation(account_db, pa.AutomationStart(legacy_mode=True, mode="sma", symbol="QQQ"))["run"]["id"]
    run_pause.pause(account_db, runs[1])
    lifecycle = standing.lifecycle_state
    with patch.object(standing, "lifecycle_state",
                      side_effect=lambda run, now=None: lifecycle(run, datetime(2026, 12, 18, 16, tzinfo=UTC))):
        state = http.get("/api/workspace").json()
    assert state["portfolio_profile_id"] == owner
    assert len(state["portfolios"]) == 3
    assert state["automations_running"] == 1
    assert state["automations_total"] == 2
    assert state["automations_by_state"] == {"running": 1, "waiting_open": 0, "paused": 1}
    by_id = {item["id"]: item for item in state["portfolios"]}
    assert by_id[portfolios[0]]["automation"]["tickers"] == ["MSFT", "SPY"]
    assert by_id[portfolios[0]]["automation"]["run_id"] == runs[0]
    assert by_id[portfolios[1]]["automation"]["state"] == "paused"
    assert by_id[portfolios[1]]["automated_symbols"] == []
    assert by_id[portfolios[1]]["paused_symbols"] == ["MSFT", "SPY"]
    with patch.object(standing, "lifecycle_state",
                      side_effect=lambda run, now=None: lifecycle(run, datetime(2026, 12, 19, 16, tzinfo=UTC))):
        weekend = http.get("/api/workspace").json()
    assert weekend["automations_by_state"] == {"running": 0, "waiting_open": 1, "paused": 1}
    waiting = next(item["automation"] for item in weekend["portfolios"] if item["id"] == portfolios[0])
    assert waiting["next_open"] == "2026-12-21T14:30:00+00:00"

    http.post("/api/auth/sign-out")
    denied = http.get("/api/workspace", params={"profile_id": owner}).json()
    assert denied["portfolios"] == [] and denied["automations_total"] == 0
    assert http.get(f"/api/paper/automation/{runs[0]}").status_code == 401
    assert http.get(f"/api/paper/automation/active/{portfolios[0]}").status_code == 401
    assert http.get("/api/paper", params={"book": portfolios[0]}).status_code == 401
    other_owner = http.post("/api/auth/sign-up", json={"display_name": "Other owner", "login": "other-owner",
                                                     "password": "Rudder!Lake7"}).json()["account"]["id"]
    assert other_owner != owner
    assert http.get(f"/api/profiles/{owner}/positions").status_code == 403
    assert http.get(f"/api/paper/automation/{runs[0]}/selection").status_code == 403
    assert http.get("/api/workspace", params={"profile_id": owner}).json()["automations_total"] == 0
    legacy = http.get("/api/workspace", params={"profile_id": workspace.DEFAULT_PROFILE_ID}).json()
    assert {p["automation"]["run_id"] for p in legacy["portfolios"] if p["automation"]} == {other}
