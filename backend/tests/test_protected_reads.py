"""Prompt 87 X4 (R1 G1/G2, Gemini #1): protected reads and legacy writes enforce the owning account."""

from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from backend import auth, database, main, paper_automation as pa
from backend.paper import transaction
from backend.workspace import DEFAULT_PROFILE_ID

SNAPSHOT = "11111111-1111-4111-8111-111111111111"
DECISION = "22222222-2222-4222-8222-222222222222"
LEGACY_SNAPSHOT = "33333333-3333-4333-8333-333333333333"
LEGACY_DECISION = "44444444-4444-4444-8444-444444444444"
PNG = b"\x89PNG\r\n\x1a\nfixture"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "protected.sqlite3"
    database.migrate_database(path)
    return path


@pytest.fixture
def http(db, monkeypatch):
    monkeypatch.setattr(main.app.state, "feed", SimpleNamespace(db_path=db), raising=False)
    auth._failures.clear()
    return TestClient(main.app, base_url="http://127.0.0.1:8001")


def sign_up(http, login):
    body = {"display_name": login.title(), "login": login, "password": "Rudder!Lake7"}
    return http.post("/api/auth/sign-up", json=body).json()["account"]["id"]


def seed(db, owner):
    with closing(sqlite3.connect(db)) as connection:
        book = connection.execute("SELECT id FROM paper_portfolios WHERE profile_id=?", (owner,)).fetchone()[0]
    with transaction(db) as connection:
        for snapshot, decision, owned in ((SNAPSHOT, DECISION, book), (LEGACY_SNAPSHOT, LEGACY_DECISION, "live")):
            connection.execute("INSERT INTO decision_snapshots VALUES (?, ?)",
                               (snapshot, json.dumps({"id": snapshot, "facts": {"account": {"book": owned}}})))
            connection.execute("INSERT INTO decisions VALUES (?, ?)",
                               (decision, json.dumps({"id": decision, "snapshot_id": snapshot})))
            connection.execute("INSERT INTO decision_captures VALUES (?, ?, ?)", (decision, snapshot, PNG))
    return book


def protected_requests(owner, book):
    snapshot_body = {"symbol": "SPY", "interval": "1m", "timestamp": "2026-12-22T15:00:00Z", "book": book}
    return [
        ("GET", f"/api/profiles/{owner}/preferences", None),
        ("GET", f"/api/profiles/{owner}/watchlists", None),
        ("GET", f"/api/decision-snapshots/{SNAPSHOT}", None),
        ("GET", f"/api/decisions/{DECISION}", None),
        ("GET", f"/api/decisions/{DECISION}/capture", None),
        ("GET", f"/api/decisions/{DECISION}/voice-summary", None),
        ("POST", "/api/decisions", {"snapshot_id": SNAPSHOT}),
        ("POST", "/api/decision-snapshots", snapshot_body),
        ("GET", f"/api/replay?symbol=SPY&start=2026-12-22T14:30:00Z&end=2026-12-22T15:00:00Z&book={book}", None),
    ]


def test_signed_out_and_other_account_cannot_read_protected_data(http, db):
    owner = sign_up(http, "owner-user")
    book = seed(db, owner)
    http.post("/api/auth/sign-out")
    for method, url, body in protected_requests(owner, book):
        assert http.request(method, url, json=body).status_code == 401, url
    sign_up(http, "other-user")
    for method, url, body in protected_requests(owner, book):
        assert http.request(method, url, json=body).status_code == 403, url


def test_owner_reads_its_own_records(http, db):
    owner = sign_up(http, "owner-user")
    seed(db, owner)
    assert http.get(f"/api/profiles/{owner}/preferences").status_code == 200
    assert http.get(f"/api/profiles/{owner}/watchlists").status_code == 200
    assert http.get(f"/api/decision-snapshots/{SNAPSHOT}").json()["id"] == SNAPSHOT
    assert http.get(f"/api/decisions/{DECISION}").json()["snapshot_id"] == SNAPSHOT
    capture = http.get(f"/api/decisions/{DECISION}/capture")
    assert capture.status_code == 200 and capture.content == PNG


def test_passwordless_records_stay_readable_without_a_session(http, db):
    owner = sign_up(http, "owner-user")
    seed(db, owner)
    http.post("/api/auth/sign-out")
    assert http.get(f"/api/profiles/{DEFAULT_PROFILE_ID}/watchlists").status_code == 200
    assert http.get(f"/api/decision-snapshots/{LEGACY_SNAPSHOT}").status_code == 200
    assert http.get(f"/api/decisions/{LEGACY_DECISION}").status_code == 200
    assert http.get(f"/api/decisions/{LEGACY_DECISION}/capture").content == PNG


def test_unknown_records_still_404(http, db):
    sign_up(http, "owner-user")
    assert http.get("/api/decision-snapshots/55555555-5555-4555-8555-555555555555").status_code == 404
    assert http.get("/api/decisions/55555555-5555-4555-8555-555555555555").status_code == 404


def test_browser_candle_routes_serve_replay_only_and_check_the_owner(http, db):
    owner = sign_up(http, "owner-user")
    book = seed(db, owner)
    run_id = pa.start_automation(db, pa.AutomationStart(legacy_mode=True, symbol="SPY", book=book, mode="sma"))["run"]["id"]
    body = {"symbol": "SPY", "interval": "1m", "timestamp": "2026-12-22T15:00:00Z", "book": book}
    job = "66666666-6666-4666-8666-666666666666"
    live = http.post(f"/api/paper/automation/{run_id}/candles", json=body)
    assert live.status_code == 409 and "Replay only" in live.json()["detail"]
    assert http.post(f"/api/paper/automation/{run_id}/jobs/{job}/analyze", json={}).status_code == 409
    http.post("/api/auth/sign-out")
    assert http.post(f"/api/paper/automation/{run_id}/candles", json=body).status_code == 401
    assert http.post(f"/api/paper/automation/{run_id}/jobs/{job}/analyze", json={}).status_code == 401


def test_records_of_a_deleted_portfolio_fail_closed(http, db):
    """AC-2: deleting the portfolio removes the only ownership link, so its saved records are refused, not public."""
    owner = sign_up(http, "owner-user")
    book = seed(db, owner)
    with transaction(db) as connection:   # what workspace.delete_portfolio removes for the book itself
        connection.execute("DELETE FROM paper_portfolios WHERE id=?", (book,))
        connection.execute("DELETE FROM paper_accounts WHERE id=?", (book,))
    reads = [f"/api/decision-snapshots/{SNAPSHOT}", f"/api/decisions/{DECISION}",
             f"/api/decisions/{DECISION}/capture", f"/api/decisions/{DECISION}/voice-summary"]
    for url in reads:
        assert http.get(url).status_code == 404, url                        # even the former owner
    http.post("/api/auth/sign-out")
    for url in reads:
        assert http.get(url).status_code == 404, url
    assert http.post("/api/decisions", json={"snapshot_id": SNAPSHOT}).status_code == 404
    assert http.get(f"/api/decisions/{LEGACY_DECISION}").status_code == 200   # the built-in ledger is unchanged


def test_replay_ledger_records_keep_their_current_access(http, db):
    """Replay ledgers exist only in paper_accounts; their ownership arrives with the Milestone C registry."""
    owner = sign_up(http, "owner-user")
    seed(db, owner)
    replay = "66666666-6666-4666-8666-666666666666"
    with transaction(db) as connection:
        connection.execute("UPDATE decision_snapshots SET snapshot_json=? WHERE id=?",
                           (json.dumps({"id": SNAPSHOT, "facts": {"account": {"book": replay}},
                                        "replay": {"book": replay, "cursor": 1}}), SNAPSHOT))
        connection.execute("INSERT INTO paper_accounts (id, symbol, cash, cursor_id) VALUES (?, 'SPY', '1000', NULL)",
                           (replay,))   # as paper.ensure_account writes a Replay ledger
    http.post("/api/auth/sign-out")
    assert http.get(f"/api/decision-snapshots/{SNAPSHOT}").status_code == 200


def test_a_ledger_reusing_a_deleted_portfolios_id_cannot_reopen_its_records(http, db):
    """AC2-1: Replay can create a ledger under a caller-chosen id. A portfolio never takes a Replay cursor, so its
    snapshots stay closed after deletion even when a ledger with the same id appears later."""
    owner = sign_up(http, "owner-user")
    book = seed(db, owner)
    with transaction(db) as connection:
        connection.execute("DELETE FROM paper_portfolios WHERE id=?", (book,))
        connection.execute("DELETE FROM paper_accounts WHERE id=?", (book,))
        connection.execute("INSERT INTO paper_accounts (id, symbol, cash, cursor_id) VALUES (?, 'SPY', '1000', NULL)",
                           (book,))   # as paper.ensure_account would write for a Replay started with that id
    reads = [f"/api/decision-snapshots/{SNAPSHOT}", f"/api/decisions/{DECISION}",
             f"/api/decisions/{DECISION}/capture", f"/api/decisions/{DECISION}/voice-summary"]
    for url in reads:
        assert http.get(url).status_code == 404, url
    http.post("/api/auth/sign-out")
    for url in reads:
        assert http.get(url).status_code == 404, url
    assert http.post("/api/decisions", json={"snapshot_id": SNAPSHOT}).status_code == 404


def test_a_replay_snapshot_whose_ledger_is_gone_fails_closed(http, db):
    owner = sign_up(http, "owner-user")
    seed(db, owner)
    replay = "77777777-7777-4777-8777-777777777777"
    with transaction(db) as connection:
        connection.execute("UPDATE decision_snapshots SET snapshot_json=? WHERE id=?",
                           (json.dumps({"id": SNAPSHOT, "facts": {"account": {"book": replay}},
                                        "replay": {"book": replay, "cursor": 1}}), SNAPSHOT))
    assert http.get(f"/api/decision-snapshots/{SNAPSHOT}").status_code == 404
