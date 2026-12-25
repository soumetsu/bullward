"""One ticker in or out of a saved watchlist (Prompt 90)."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import auth
from backend.main import app
from backend.workspace import initialize_workspace

HOLDINGS = "Symbol,Quantity,Price,Value $,Gain/Loss $\nSPY,2,50,100,10"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    db = tmp_path / "lists.sqlite3"
    initialize_workspace(db)
    monkeypatch.setattr(app.state, "feed", SimpleNamespace(db_path=db), raising=False)
    with sqlite3.connect(db) as connection:
        profile = connection.execute("SELECT id FROM workstation_profiles LIMIT 1").fetchone()[0]
    http = TestClient(app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8001")
    http.db, http.profile, http.path = db, profile, f"/api/profiles/{profile}/watchlists"
    return http


def make(http, *symbols, **extra):
    made = http.post(http.path, json={"name": "Mine", "symbols": list(symbols), **extra})
    assert made.status_code == 200, made.text
    return made.json()["id"]


def rows(http, key):
    return next(item["rows"] for item in http.get(http.path).json() if item["id"] == key)


def names(http, key):
    return [row["symbol"] for row in rows(http, key)]


def test_add_and_remove_one_ticker(desk):
    key = make(desk, "SPY", "QQQ")
    assert desk.put(f"{desk.path}/{key}/symbols/brk.b").status_code == 204
    assert names(desk, key) == ["SPY", "QQQ", "BRK.B"]
    assert desk.put(f"{desk.path}/{key}/symbols/BRK.B").status_code == 204      # twice is once
    assert names(desk, key) == ["SPY", "QQQ", "BRK.B"]
    assert desk.delete(f"{desk.path}/{key}/symbols/spy").status_code == 204
    assert desk.delete(f"{desk.path}/{key}/symbols/SPY").status_code == 204
    assert names(desk, key) == ["QQQ", "BRK.B"]


def test_imported_holdings_of_other_tickers_stay(desk):
    key = make(desk, "QQQ", data=HOLDINGS)
    before = {row["symbol"]: row for row in rows(desk, key)}
    assert before["SPY"]["shares"] == "2"
    desk.put(f"{desk.path}/{key}/symbols/AAPL")
    desk.delete(f"{desk.path}/{key}/symbols/QQQ")
    assert rows(desk, key) == [before["SPY"], {"symbol": "AAPL"}]


def test_the_name_and_the_portfolio_tag_stay(desk):
    key = make(desk, "SPY", tag="live")
    desk.put(f"{desk.path}/{key}/symbols/AAPL")
    assert [(item["name"], item["tag"]) for item in desk.get(desk.path).json()] == [("Mine", "live")]


def test_limits_and_bad_tickers(desk):
    key = make(desk, "SPY")
    refused = desk.delete(f"{desk.path}/{key}/symbols/SPY")
    assert refused.status_code == 409 and "at least one ticker" in refused.json()["detail"]
    assert names(desk, key) == ["SPY"]
    for bad in ("1ABC", "A B", "TOOLONGTICKERSYMBOL", "SPY;DROP"):
        assert desk.put(f"{desk.path}/{key}/symbols/{bad}").status_code == 422, bad
    full = make(desk, *(f"T{number}" for number in range(500)))
    assert desk.put(f"{desk.path}/{full}/symbols/SPY").status_code == 409
    assert desk.put(f"{desk.path}/{full}/symbols/T7").status_code == 204        # it is there already
    assert len(names(desk, full)) == 500


def test_unknown_or_foreign_lists_are_refused(desk):
    key = make(desk, "SPY")
    other = desk.post("/api/profiles", json={"name": "Other", "avatar": "O", "bio": ""}).json()["id"]
    for path in (f"{desk.path}/{uuid4()}", f"/api/profiles/{other}/watchlists/{key}"):
        assert desk.put(path + "/symbols/AAPL").status_code == 404
        assert desk.delete(path + "/symbols/SPY").status_code == 404
    assert names(desk, key) == ["SPY"]


def test_a_protected_profile_needs_its_session(desk, monkeypatch):
    key = make(desk, "SPY", "QQQ")
    asked = []

    def refuse(path, profile, token):
        asked.append((path, profile))
        raise auth.AuthError(401, "Sign in to change this account.")
    monkeypatch.setattr(auth, "require_profile_write", refuse)
    assert desk.put(f"{desk.path}/{key}/symbols/AAPL").status_code == 401
    assert desk.delete(f"{desk.path}/{key}/symbols/SPY").status_code == 401
    assert asked == [(desk.db, desk.profile)] * 2
    with sqlite3.connect(desk.db) as connection:
        items = json.loads(connection.execute("SELECT items FROM watchlists WHERE id=?", (key,)).fetchone()[0])
    assert [row["symbol"] for row in items] == ["SPY", "QQQ"]


def test_two_windows_at_once_keep_both_tickers(desk):
    key = make(desk, "SPY")
    wanted = [f"T{number}" for number in range(12)]
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda symbol: desk.put(f"{desk.path}/{key}/symbols/{symbol}").status_code, wanted))
    assert codes == [204] * 12
    assert sorted(names(desk, key)) == sorted(["SPY", *wanted])


def test_the_editor_does_not_undo_a_change_made_in_another_window(desk):
    key = make(desk, "QQQ", data=HOLDINGS)
    edit = {"id": key, "name": "Renamed", "symbols": ["SPY", "QQQ", "MSFT"], "base": ["QQQ", "SPY"]}
    desk.put(f"{desk.path}/{key}/symbols/NVDA")
    refused = desk.post(desk.path, json=edit)
    assert refused.status_code == 409 and "another window" in refused.json()["detail"]
    assert names(desk, key) == ["QQQ", "SPY", "NVDA"]
    desk.delete(f"{desk.path}/{key}/symbols/NVDA")
    desk.delete(f"{desk.path}/{key}/symbols/QQQ")
    assert desk.post(desk.path, json=edit).status_code == 409           # a removal is a change too
    desk.put(f"{desk.path}/{key}/symbols/QQQ")                          # as at the start, in another order
    assert desk.post(desk.path, json=edit).status_code == 200
    assert names(desk, key) == ["SPY", "QQQ", "MSFT"] and rows(desk, key)[0]["shares"] == "2"
