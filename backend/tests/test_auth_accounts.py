from contextlib import closing
from datetime import timedelta
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from backend import auth, database, main
from backend.workspace import DEFAULT_PROFILE_ID


@pytest.fixture
def account_db(tmp_path):
    path = tmp_path / "accounts.sqlite3"
    database.migrate_database(path)
    return path


@pytest.fixture
def http(account_db, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=account_db), raising=False)
    auth._failures.clear()
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


def signup_payload(**overrides):
    return {
        "display_name": "Morgan Lee",
        "login": "morgan@example.test",
        "password": "Rudder!Lake7",
        **overrides,
    }


def test_v8_rows_migrate_to_v9_without_claiming_legacy_profile(tmp_path):
    path = tmp_path / "v8.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 8):
        database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='profile_credentials'").fetchone() is None
        connection.execute("INSERT INTO workstation_profiles VALUES ('p-legacy','Legacy','🦉','kept')")
    database.migrate_database(path)
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute(
            "SELECT name FROM workstation_profiles WHERE id=?", (DEFAULT_PROFILE_ID,)
        ).fetchone() == ("Default",)
        assert connection.execute("SELECT bio FROM workstation_profiles WHERE id='p-legacy'").fetchone() == ("kept",)
        assert connection.execute("SELECT count(*) FROM profile_credentials").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM account_preferences").fetchone()[0] == 0


def test_sign_up_sign_out_and_sign_in_flow(http):
    created = http.post("/api/auth/sign-up", json=signup_payload())
    assert created.status_code == 201
    profile_id = created.json()["account"]["id"]
    assert created.cookies.get(auth.COOKIE_NAME)
    assert http.get("/api/auth/current").json()["account"]["id"] == profile_id

    signed_out = http.post("/api/auth/sign-out")
    assert signed_out.status_code == 204
    assert http.get("/api/auth/current").json()["account"] is None

    wrong = http.post("/api/auth/sign-in", json={"login": "morgan@example.test", "password": "Wrong!Pass8"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == "Username/email or password is incorrect."
    signed_in = http.post("/api/auth/sign-in", json={"login": "MORGAN@example.test", "password": "Rudder!Lake7"})
    assert signed_in.status_code == 200
    assert signed_in.json()["account"]["id"] == profile_id


def test_duplicate_login_and_claim_default_passwordless_profile(http):
    claim = http.post("/api/auth/sign-up", json=signup_payload(profile_id=DEFAULT_PROFILE_ID))
    assert claim.status_code == 201
    assert claim.json()["account"]["id"] == DEFAULT_PROFILE_ID
    duplicate = http.post("/api/auth/sign-up", json=signup_payload(display_name="Other"))
    assert duplicate.status_code == 409
    assert "already in use" in duplicate.json()["detail"]


def test_expired_session_is_not_current(account_db):
    account = auth.create_account(account_db, auth.SignUp(**signup_payload()))
    token, _ = auth.create_session(account_db, account["id"], lifetime=timedelta(seconds=-1))
    assert auth.account_for_token(account_db, token) is None


def test_preferences_round_trip_seeds_watchlist_and_requires_session(http, account_db):
    created = http.post("/api/auth/sign-up", json=signup_payload()).json()
    profile_id = created["account"]["id"]
    preferences = {
        "version": 1,
        "completed": True,
        "goals": ["active_trading", "growth"],
        "horizons": ["intraday", "swing"],
        "default_horizon": "swing",
        "experience": {"stocks": "intermediate", "options": "beginner", "algorithmic": "none"},
        "brokerages": ["schwab"],
        "link_timing": "later",
        "risk_tolerance": "balanced",
        "default_risk_percent": 1.25,
        "instruments": ["stocks", "etfs"],
        "preferred_tickers": ["SPY", "qqq", "SPY"],
        "seed_watchlist": True,
        "ai_assistance": "suggestions",
    }
    saved = http.put(f"/api/profiles/{profile_id}/preferences", json=preferences)
    assert saved.status_code == 200
    assert saved.json()["preferred_tickers"] == ["SPY", "QQQ"]
    assert http.get(f"/api/profiles/{profile_id}/preferences").json()["default_horizon"] == "swing"
    with closing(sqlite3.connect(account_db)) as connection:
        items = connection.execute(
            "SELECT items FROM watchlists WHERE owner=? AND name='Getting started'", (profile_id,)
        ).fetchone()[0]
    assert '"SPY"' in items and '"QQQ"' in items
    http.post("/api/auth/sign-out")
    assert http.put(f"/api/profiles/{profile_id}/preferences", json=preferences).status_code == 401


def test_legacy_passwordless_profile_writes_still_work(http):
    response = http.patch(
        f"/api/profiles/{DEFAULT_PROFILE_ID}",
        json={"name": "Legacy owner", "avatar": "●", "bio": "Still local"},
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Legacy owner"


def test_all_portfolios_positions_are_aggregated_with_portfolio_identity(http, account_db):
    with closing(sqlite3.connect(account_db)) as connection, connection:
        connection.execute("UPDATE paper_accounts SET shares=2, cost_basis='300' WHERE id='live'")
        connection.execute("INSERT INTO paper_accounts (id,symbol,cash) VALUES ('second','MSFT','500')")
        connection.execute(
            "INSERT INTO paper_portfolios (id,profile_id,name,symbol,starting_cash) VALUES (?,?,?,?,?)",
            ("second", DEFAULT_PROFILE_ID, "Swing", "★", "500"),
        )
        connection.execute("INSERT INTO paper_positions VALUES ('second','NVDA',3,'240')")
    response = http.get(f"/api/profiles/{DEFAULT_PROFILE_ID}/positions")
    assert response.status_code == 200
    payload = response.json()
    assert payload["portfolio_count"] == 2
    assert {(row["portfolio_name"], row["symbol"]) for row in payload["items"]} == {
        ("Default", "AAPL"), ("Swing", "NVDA")
    }
    assert payload["totals"] == {"market_value": "540", "cost_basis": "540", "open_pnl": "0"}


def test_password_and_session_storage_never_keep_plaintext(http, account_db):
    created = http.post("/api/auth/sign-up", json=signup_payload())
    token = created.cookies.get(auth.COOKIE_NAME)
    set_cookie = created.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie
    with closing(sqlite3.connect(account_db)) as connection:
        dump = "\n".join(connection.iterdump())
    assert "Rudder!Lake7" not in dump
    assert token not in dump
    with closing(sqlite3.connect(account_db)) as connection:
        stored = connection.execute("SELECT token_hash FROM auth_sessions").fetchone()[0]
    assert stored == auth._token_digest(token)


def test_weak_password_and_bad_login_are_rejected_with_specific_messages(http):
    weak = http.post("/api/auth/sign-up", json=signup_payload(password="short"))
    assert weak.status_code == 422
    assert "at least 10 characters" in weak.text
    simple = http.post("/api/auth/sign-up", json=signup_payload(password="alllowercase"))
    assert "three of" in simple.text
    login = http.post("/api/auth/sign-up", json=signup_payload(login="a b"))
    assert login.status_code == 422


def test_sign_in_unknown_login_and_throttle(http):
    http.post("/api/auth/sign-up", json=signup_payload())
    http.post("/api/auth/sign-out")
    unknown = http.post("/api/auth/sign-in", json={"login": "nobody here", "password": "x"})
    assert unknown.status_code == 401
    for _ in range(auth.MAX_FAILURES):
        assert http.post("/api/auth/sign-in", json={"login": "morgan@example.test", "password": "Nope!Nope1"}).status_code == 401
    throttled = http.post("/api/auth/sign-in", json={"login": "morgan@example.test", "password": "Rudder!Lake7"})
    assert throttled.status_code == 429


def test_sign_out_revokes_the_server_session(http, account_db):
    created = http.post("/api/auth/sign-up", json=signup_payload())
    token = created.cookies.get(auth.COOKIE_NAME)
    http.post("/api/auth/sign-out")
    assert auth.account_for_token(account_db, token) is None
    with closing(sqlite3.connect(account_db)) as connection:
        assert connection.execute("SELECT revoked_at FROM auth_sessions").fetchone()[0]


def test_current_account_includes_preferences_and_defaults(http):
    assert http.get("/api/auth/current").json() == {"account": None, "preferences": None}
    created = http.post("/api/auth/sign-up", json=signup_payload()).json()
    current = http.get("/api/auth/current").json()
    assert current["account"]["login"] == "morgan@example.test"
    assert current["preferences"]["completed"] is False
    assert current["preferences"]["version"] == auth.PREFERENCES_VERSION
    assert created["preferences"]["updated_at"] is None


def test_preferences_do_not_seed_watchlist_unless_chosen(http, account_db):
    profile_id = http.post("/api/auth/sign-up", json=signup_payload()).json()["account"]["id"]
    saved = http.put(f"/api/profiles/{profile_id}/preferences",
                     json={"preferred_tickers": ["NVDA"], "horizons": ["swing"], "default_horizon": "swing"})
    assert saved.status_code == 200
    with closing(sqlite3.connect(account_db)) as connection:
        assert connection.execute("SELECT count(*) FROM watchlists WHERE owner=?", (profile_id,)).fetchone()[0] == 0
    bad = http.put(f"/api/profiles/{profile_id}/preferences", json={"horizons": ["swing"], "default_horizon": "scalp"})
    assert bad.status_code == 422


def test_credentialed_books_require_their_own_session(http, account_db):
    owner = http.post("/api/auth/sign-up", json=signup_payload()).json()["account"]["id"]
    with closing(sqlite3.connect(account_db)) as connection:
        book = connection.execute("SELECT id FROM paper_portfolios WHERE profile_id=?", (owner,)).fetchone()[0]
    http.post("/api/auth/sign-out")
    order = {"book": book, "symbol": "SPY", "action": "buy", "quantity": 1,
             "request_id": "6f1b8a52-58b0-4e43-9b3e-0b1f2d3c4a5b"}
    assert http.post("/api/paper/orders", json=order).status_code == 401
    assert http.patch(f"/api/profiles/{owner}/portfolios/{book}", json={"name": "X", "symbol": "★"}).status_code == 401
    other = http.post("/api/auth/sign-up", json=signup_payload(login="other-user", display_name="Other")).json()
    assert other["account"]["id"] != owner
    forbidden = http.patch(f"/api/profiles/{owner}/portfolios/{book}", json={"name": "X", "symbol": "★"})
    assert forbidden.status_code == 403
    # The passwordless default profile stays writable without any session.
    legacy = http.patch(f"/api/profiles/{DEFAULT_PROFILE_ID}/portfolios/live", json={"name": "Main", "symbol": "★"})
    assert legacy.status_code == 200


def test_all_portfolios_positions_use_import_marks_and_option_contracts(http, account_db):
    with closing(sqlite3.connect(account_db)) as connection, connection:
        connection.execute("INSERT INTO paper_positions VALUES ('live','MSFT',2,'600')")
        connection.execute(
            "INSERT INTO opening_positions (book,symbol,shares,basis,value,imported) VALUES (?,?,?,?,?,?)",
            ("live", "MSFT", 2, "600", "800", "2026-12-01T00:00:00+00:00"),
        )
    payload = http.get(f"/api/profiles/{DEFAULT_PROFILE_ID}/positions").json()
    row = next(item for item in payload["items"] if item["symbol"] == "MSFT")
    assert row["value"] == "800" and row["gain"] == "200" and row["source"] == "import"
    assert row["account_type"] == "local_paper" and row["portfolio_id"] == "live"
    workspace = http.get("/api/workspace").json()
    card = next(p for p in workspace["portfolios"] if p["id"] == "live")
    assert {d["symbol"]: d["value"] for d in card["position_details"]}["MSFT"] == "800"


def test_unknown_profile_positions_is_404(http):
    assert http.get("/api/profiles/7c2d6f0a-0000-4000-8000-000000000099/positions").status_code == 404


def test_scanner_membership_setting_is_scoped_to_authenticated_portfolio_run(http):
    owner = http.post("/api/auth/sign-up", json=signup_payload(profile_id=DEFAULT_PROFILE_ID)).json()["account"]["id"]
    run = http.post("/api/paper/automation/start", json={"symbol": "SPY", "scanner": True, "book": "live"})
    assert run.status_code == 201
    row = run.json()["run"]
    url = f"/api/ai/scanner/{owner}/portfolios/live"
    assert http.get(url).json()["enabled"] is False
    assert http.put(url, json={"run_id": row["id"], "enabled": "true"}).status_code == 422
    assert http.put(url, json={"run_id": row["id"], "enabled": True}).json()["enabled"] is True

    other = http.post("/api/auth/sign-up", json=signup_payload(
        display_name="Other", login="other@example.test",
    )).json()["account"]["id"]
    assert http.put(url, json={"run_id": row["id"], "enabled": False}).status_code == 403
    assert http.put(f"/api/ai/scanner/{other}/portfolios/live",
                    json={"run_id": row["id"], "enabled": False}).status_code == 403


def test_another_site_cannot_sign_the_owner_out(http):
    """A form on another page may post here (Prompt 87 G, L6): the answer must not delete the cookie."""
    answer = http.post("/api/auth/sign-out", headers={"Origin": "https://evil.example"})
    assert answer.status_code == 403 and "set-cookie" not in answer.headers
    assert http.post("/api/auth/sign-out", headers={"Origin": "http://127.0.0.1:5175"}).status_code == 204
