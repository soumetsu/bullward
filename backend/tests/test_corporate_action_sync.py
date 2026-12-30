"""Corporate actions (Prompt 101): the shared Massive key, the nightly allowance, Webull and the HTTP routes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2 as httpx
import pytest

from backend import auth, corporate_action_routes as routes, corporate_action_sources as sources, corporate_actions as actions
from backend import database, news, webull

NIGHT = datetime(2026, 12, 30, 2, tzinfo=UTC)       # 21:00 in New York on December 29
PROFILE = "00000000-0000-4000-8000-000000000001"
KEY = "test-massive-key"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "actions.sqlite3"
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.executemany("INSERT INTO history_bars VALUES (?,'1d',1700000000000,?,1,1,1,1,0,NULL,NULL,'regular',1,1800000000000)",
                               [("ABC", "schwab"), ("BRK/B", "schwab"), ("OLD", "massive")])
        connection.commit()
    return path


@pytest.fixture
def massive(monkeypatch):
    """A quiet key, a recording provider and a clock that the test moves."""
    clock = [10_000.]
    monkeypatch.setenv("MASSIVE_API_KEY", KEY)
    monkeypatch.setattr(news, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(news, "_massive", {"inflight": 0, "last": 0., "until": 0.})
    state = SimpleNamespace(requests=[], status=200, body={"status": "OK", "results": []}, headers={}, error=None,
                            later=lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    async def handle(request):
        state.requests.append(request)
        if state.error:
            raise state.error
        return httpx.Response(state.status, json=state.body, headers=state.headers)
    monkeypatch.setattr(news, "_transport_override", [httpx.MockTransport(handle)])
    monkeypatch.setattr(news, "_async_client", None)
    return state


def used(db, now=NIGHT):
    return actions._budget(db, actions.massive_night(now))["used"]


# --------------------------------------------------------------------------- the shared key

async def test_news_makes_the_key_busy_and_429_makes_it_wait(massive):
    assert news.provider_idle()
    massive.body = {"results": []}
    await news.fetch_news("AAA", ttl=0)
    assert not news.provider_idle() and await news.idle_get("/stocks/v1/splits", {}) is None
    massive.later(59)
    assert not news.provider_idle()
    massive.later(1)
    assert news.provider_idle()
    massive.status, massive.headers = 429, {"retry-after": "600"}
    await news.fetch_news("BBB", ttl=0)
    massive.later(599)
    assert not news.provider_idle()
    massive.later(1)
    assert news.provider_idle()
    assert len(massive.requests) == 2


async def test_a_running_news_request_and_a_fresh_start_count_as_busy(massive, monkeypatch):
    with news._massive_call():
        massive.later(500)
        assert not news.provider_idle()
    monkeypatch.setattr(news, "_massive", {"inflight": 0, "last": news.time.monotonic(), "until": 0.})
    assert not news.provider_idle()     # a restart does not know what was sent before it


async def test_the_key_serves_only_two_supplement_paths(massive):
    for path in ("/v2/reference/news", "/stocks/v1/dividends/../x", "https://example.test/stocks/v1/splits"):
        with pytest.raises(ValueError):
            await news.idle_get(path, {})
    assert massive.requests == []


# --------------------------------------------------------------------------- the nightly allowance

async def test_two_requests_a_night_over_restarts_and_then_none(db, massive):
    massive.body = {"status": "OK", "results": [{"id": "s", "ticker": "BRK.B", "execution_date": "2026-01-05", "split_from": 1, "split_to": 2}]}
    assert await actions.sync_massive(db, now=NIGHT) == "ok"
    assert await actions.sync_massive(db, now=NIGHT) == "news_first" and used(db) == 1
    massive.later(60)
    massive.body = {"status": "OK", "results": []}
    assert await actions.sync_massive(db, now=NIGHT + timedelta(hours=5)) == "ok"      # after midnight, same night
    massive.later(3600)
    assert await actions.sync_massive(db, now=NIGHT + timedelta(hours=6)) == "night_done"
    splits, dividends = massive.requests
    assert (splits.url.path, dividends.url.path) == ("/stocks/v1/splits", "/stocks/v1/dividends")
    params = dict(splits.url.params)
    assert params["ticker.any_of"] == "SPY,ABC,BRK.B" and params["execution_date.gte"] == "2024-12-31"
    assert KEY not in str(splits.url) and splits.headers["authorization"] == f"Bearer {KEY}"
    assert actions.list_events(db, "BRK/B")[0]["split_to"] == 2
    result = actions.load_actions(db, ["ABC"], "2025-01-02", "2026-12-28", now=NIGHT)
    assert result == {"events": {}, "errors": [], "warnings": []}
    # The evening's answer holds for the day that has just ended, so the next day has no gap before it. No further.
    later = NIGHT + timedelta(hours=18)
    assert actions.load_actions(db, ["ABC"], "2025-01-02", "2026-12-29", now=later)["errors"] == []
    assert len(actions.load_actions(db, ["ABC"], "2025-01-02", "2026-12-29", now=later + timedelta(days=1))["errors"]) == 1
    assert "2024-12-02 to 2024-12-31" in actions.load_actions(db, ["ABC"], "2024-12-02", "2026-12-28", now=NIGHT)["errors"][0]
    with pytest.raises(sqlite3.IntegrityError), actions._writer(db) as connection:
        connection.execute("UPDATE corp_action_budget SET used=3")


async def test_failures_spend_the_allowance_and_the_other_kind_goes_next(db, massive):
    massive.error = httpx.ReadTimeout("slow")
    assert await actions.sync_massive(db, now=NIGHT) == "error"
    massive.later(60)
    assert await actions.sync_massive(db, now=NIGHT + timedelta(minutes=2)) == "error"
    massive.later(60)
    assert await actions.sync_massive(db, now=NIGHT + timedelta(minutes=4)) == "night_done"
    assert [request.url.path for request in massive.requests] == ["/stocks/v1/splits", "/stocks/v1/dividends"]


@pytest.mark.parametrize("status,result", [(429, "throttled"), (403, "not_entitled"), (500, "error")])
async def test_refusals(db, massive, status, result):
    massive.status = status
    assert await actions.sync_massive(db, now=NIGHT) == result
    massive.later(7200)
    again = await actions.sync_massive(db, now=NIGHT + timedelta(hours=2))
    assert (again, len(massive.requests)) == (("night_done", 1) if status == 429 else (result, 2))
    if status == 403:       # both kinds refused: nothing is asked for a week
        assert await actions.sync_massive(db, now=NIGHT + timedelta(days=1)) == "current"
        massive.later(7200)
        assert await actions.sync_massive(db, now=NIGHT + timedelta(days=8)) == "not_entitled"


async def test_no_request_by_day_without_a_key_or_when_news_steps_in(db, massive, monkeypatch):
    assert await actions.sync_massive(db, now=NIGHT + timedelta(hours=12)) == "daytime"
    reserve = actions._reserve

    def news_starts(path, night):
        massive.later(1)
        news._massive["last"] = news.time.monotonic()
        return reserve(path, night)
    monkeypatch.setattr(actions, "_reserve", news_starts)
    assert await actions.sync_massive(db, now=NIGHT) == "news_first" and used(db) == 0
    monkeypatch.setenv("MASSIVE_API_KEY", "")
    assert await actions.sync_massive(db, now=NIGHT) == "unconfigured" and massive.requests == []


@pytest.mark.thread
def test_the_allowance_holds_under_concurrency(db):
    with ThreadPoolExecutor(8) as pool:
        granted = list(pool.map(lambda _: actions._reserve(db, "2026-12-29"), range(16)))
    assert sum(granted) == 2


def test_night_names():
    at = lambda text: actions.massive_night(datetime.fromisoformat(text))       # noqa: E731
    assert at("2026-12-29T20:00-05:00") == at("2026-12-30T05:59-05:00") == "2026-12-29"
    assert at("2026-12-29T19:59-05:00") is at("2026-12-29T06:00-05:00") is None


# --------------------------------------------------------------------------- State Street download

async def test_download_is_fixed_capped_and_sends_no_key(massive, monkeypatch):
    content, modified = await actions._download(sources.ISSUER_DISTRIBUTIONS)
    request, = massive.requests
    assert (request.url.scheme, request.url.host) == ("https", "www.ssga.com") and "authorization" not in request.headers
    assert content and modified is None and news.provider_idle()
    monkeypatch.setattr(sources, "MAX_DOWNLOAD", 5)
    with pytest.raises(sources.SourceError, match="too_large"):
        await actions._download(sources.ISSUER_DISTRIBUTIONS)
    massive.status, massive.headers = 302, {"location": "https://example.test/x"}
    with pytest.raises(sources.SourceError, match="http_302"):
        await actions._download(sources.ISSUER_DISTRIBUTIONS)


# --------------------------------------------------------------------------- Webull

async def test_webull_waits_for_its_routes_to_be_listed(db, monkeypatch):
    monkeypatch.setattr(webull, "PRODUCTION_ROUTES", frozenset({("GET", webull.SNAPSHOTS)}))
    assert await actions.sync_webull(db) == "not_enabled"


async def test_webull_pages_a_fund_and_uses_the_calendar_for_a_share(db):
    asked, now = [], datetime(2026, 12, 30, 12, tzinfo=UTC)

    async def request(path, params):
        asked.append((path, params["symbol"], params.get("pagination_key")))
        if path == sources.DIVIDEND_CALENDAR:
            return []
        if path == sources.FUND_SPLITS:
            return []
        if params["symbol"] != "ABC":
            return {"data": []}
        row = {"share_date": "2025-03-14T00:00:00.000+0000", "dps": "0.5"}
        if params.get("pagination_key"):
            return {"data": [row]}
        return {"data": [row | {"share_date": "2026-03-13T00:00:00.000+0000"}], "pagination_key": "next"}
    assert await actions.sync_webull(db, now=now, request=request, pause=0) == "ok"
    assert await actions.sync_webull(db, now=now, request=request, pause=0) == "current"
    assert asked == [(sources.FUND_DIVIDENDS, "ABC", None), (sources.FUND_DIVIDENDS, "ABC", "next"), (sources.FUND_SPLITS, "ABC", None)]
    result = actions.load_actions(db, ["ABC"], "2025-03-14", "2026-12-29", now=now)
    assert result["errors"] == [] and list(result["events"]) == ["2025-03-14", "2026-03-13"]


async def test_webull_without_access_is_left_alone_for_a_week(db):
    calls = []

    async def request(path, params):
        calls.append(path)
        raise webull.WebullError("subscription", 403)
    now = datetime(2026, 12, 30, 12, tzinfo=UTC)
    for wait in (0, 1, 6):
        assert await actions.sync_webull(db, now=now + timedelta(days=wait), request=request, pause=0) == "not_entitled"
    assert len(calls) == 1


# --------------------------------------------------------------------------- the task

async def test_run_respects_the_switches_and_survives_a_failing_source(db, monkeypatch):
    seen = []

    async def job(path):
        seen.append(path)
        raise RuntimeError("down")
    for name in ("sync_issuer", "sync_webull", "sync_massive"):
        monkeypatch.setattr(actions, name, job)
    await asyncio.wait_for(actions.run(db), 1)          # INVEST_LIVE_FEED=0 in tests
    monkeypatch.setenv("INVEST_LIVE_FEED", "1")
    monkeypatch.setenv("BULLWARD_CORPORATE_ACTIONS", "0")
    await asyncio.wait_for(actions.run(db), 1)
    assert seen == []
    monkeypatch.setenv("BULLWARD_CORPORATE_ACTIONS", "1")
    job.__name__ = "job"
    task = asyncio.create_task(actions.run(db, startup_seconds=0, idle_seconds=0))
    while len(seen) < 6:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --------------------------------------------------------------------------- routes

@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(routes.router)
    app.state.feed = SimpleNamespace(db_path=db)
    with TestClient(app) as found:
        yield found


BODY = {"profile_id": PROFILE, "origin": "Company page", "csv": "symbol,kind,ex_date,cash_amount\nABC,distribution,2018-02-09,0.63\n"}
BASE = "/api/corporate-actions"
ACCOUNT = {"display_name": "Owner", "login": "owner_one", "password": "a-long-Passphrase-42"}


@pytest.mark.thread
def test_routes_import_read_and_take_back(client):
    assert client.post(f"{BASE}/import", json=BODY).json()["dry_run"] is True
    done = client.post(f"{BASE}/import", json=BODY | {"dry_run": False}).json()
    assert done["added"] == 1
    events = client.get(f"{BASE}/events", params={"profile_id": PROFILE, "symbol": "abc"}).json()["events"]
    assert [(row["cash"], row["source"], row["origin"]) for row in events] == [(.63, "csv", "Company page")]
    report = client.get(f"{BASE}/coverage", params={"profile_id": PROFILE, "symbols": "SPY,ABC"}).json()
    assert report["ready"] is False and report["start"] == "2017-01-01" and report["imports"][0]["batch_id"] == done["batch_id"]
    assert client.delete(f"{BASE}/import/{done['batch_id']}", params={"profile_id": PROFILE}).json()["withdrawn"] == 1
    bad = client.post(f"{BASE}/import", json=BODY | {"csv": "x\n1"})
    assert bad.status_code == 422 and "columns" in bad.json()["detail"]["problems"][0]
    assert client.post(f"{BASE}/import", json=BODY | {"url": "https://example.test"}).status_code == 422


@pytest.mark.thread
def test_routes_show_an_import_to_its_own_profile_only(client, db):
    other = "00000000-0000-4000-8000-0000000000aa"
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("INSERT INTO workstation_profiles VALUES (?, 'Other', '', '')", (other,))
        connection.commit()
    look = {"symbols": "ABC", "start": "2018-01-02", "end": "2018-12-31"}
    read = lambda path, profile, **extra: client.get(BASE + path, params={"profile_id": profile, **extra}).json()     # noqa: E731
    before = read("/coverage", other, **look)
    claim = {"coverage_start": "2018-01-02", "coverage_end": "2018-12-31", "coverage_kinds": ["distribution"], "dry_run": False}
    batch = client.post(f"{BASE}/import", json=BODY | claim | {"origin": "Private note"}).json()["batch_id"]
    assert read("/coverage", other, **look) == before and read("/events", other, symbol="ABC", history=True) == {"events": []}
    assert len(read("/coverage", PROFILE, **look)["errors"]) == len(before["errors"]) - 1
    assert client.delete(f"{BASE}/import/{batch}", params={"profile_id": other}).status_code == 404
    assert client.get(f"{BASE}/coverage", params={"profile_id": PROFILE, "interval": "2h"}).status_code == 422
    assert read("/coverage", PROFILE, interval="5m", **look)["events"] == 1


@pytest.mark.thread
def test_every_route_is_paper_local_and_owned(client, db):
    batch = "0" * 32
    calls = [("GET", "/coverage", {}), ("GET", "/events", {"symbol": "SPY"}), ("DELETE", f"/import/{batch}", {}), ("POST", "/import", None)]

    def send(method, path, params, profile, **extra):
        if params is None:
            return client.request(method, BASE + path, json=BODY | {"profile_id": profile}, **extra).status_code
        return client.request(method, BASE + path, params=params | {"profile_id": profile}, **extra).status_code
    owner = auth.create_account(db, auth.SignUp(**ACCOUNT))
    owner = str(owner["id"] if isinstance(owner, dict) else owner)
    for call in calls:
        assert send(*call, PROFILE, headers={"X-Bullward-Environment": "paper, live"}) == 403
        assert send(*call, PROFILE, headers={"Origin": "https://example.test"}) == 403
        assert send(*call, "00000000-0000-4000-8000-00000000dead") == 404
        assert send(*call, owner) == 401
