"""Prompt 101: the option quote recorder, licensed imports, coverage and the v23 migration."""
import asyncio
from contextlib import closing, contextmanager
import csv
from datetime import UTC, date, datetime, timedelta
import io
import json
import sqlite3
from unittest.mock import patch

import httpx2 as httpx
import pytest

from backend import data_source, database, option_history as oh, schwab
from backend.paper import transaction
from backend.tests.option_history_fixtures import (DAY, EXPIRY, OTHER, PROFILE, chain, code, database_at, et, ms, quote, raw_chain)

SPOTS = {u: 100.0 for u in oh.UNDERLYINGS} | {"SPY": 600.0}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class Market:
    """Answers Schwab's two market-data paths, and records every request the real client makes."""

    def __init__(self, clock):
        self.clock, self.requests, self.on_chain, self.hook = clock, [], None, None

    def rows(self, underlying):
        return chain(underlying, SPOTS[underlying], self.clock())

    def __call__(self, request):
        self.requests.append(request)
        if self.hook:
            self.hook(request)
        if request.url.path == schwab.CHAINS_PATH:
            underlying = request.url.params["symbol"]
            body = raw_chain(underlying, SPOTS[underlying], self.clock(), self.rows(underlying))
            answer = self.on_chain(underlying, body) if self.on_chain else body
            return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
        assert request.url.path == schwab.QUOTES_PATH, request.url.path
        out = {}
        for name in request.url.params["symbols"].split(","):
            info = schwab.parse_option(name)
            q = quote(info["underlying"], info["kind"], info["strike"], SPOTS[info["underlying"]], self.clock())
            out[name] = {"symbol": name, "assetMainType": "OPTION", "realtime": True, "quote": {
                "bidPrice": q["bid"], "askPrice": q["ask"], "bidSize": 9, "askSize": 9, "totalVolume": 10, "openInterest": 20,
                "volatility": 30, "delta": q["delta"], "quoteTime": q["quote_time_ms"]}}
        return httpx.Response(200, json=out)


@pytest.fixture
def clock():
    return Clock(et(10, 0, 20))


@pytest.fixture
def market(clock):
    return Market(clock)


@pytest.fixture
def client(tmp_path, market, clock, monkeypatch):
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "client-id-000")
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "secret-000")
    monkeypatch.setenv("INVEST_DATA_SOURCE", "auto")
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    data_source.set_resolver(None)
    path = tmp_path / "token.json"
    far = clock().timestamp() + 60 * 86400
    path.write_text(json.dumps({"access_token": "ACCESS", "refresh_token": "REFRESH", "access_expires_at": far, "refresh_expires_at": far}))
    yield schwab.SchwabClient(clock=lambda: clock().timestamp(), transport=httpx.MockTransport(market), path=path)
    data_source.set_resolver(None)


def rows(db, sql, *args):
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(r) for r in connection.execute(sql, args)]


async def capture(db, client, clock):
    return await oh.capture_slot(db, client=client, clock=clock, sleep=clock.sleep)


# ------------------------------------------------------------------------------------------- recorder

async def test_a_slot_is_captured_once_with_market_data_gets_only(tmp_path, client, market, clock):
    db = database_at(tmp_path)
    assert await capture(db, client, clock) == {"status": "ok", "captured": 10, "remaining": 0}
    assert [(r.method, r.url.path) for r in market.requests] == [("GET", schwab.CHAINS_PATH)] * 10
    asked = market.requests[0].url.params
    assert (asked["fromDate"], asked["toDate"], asked["contractType"]) == ("2027-01-15", "2027-02-14", "ALL")

    snaps = rows(db, "SELECT * FROM option_history_snapshots")
    assert {s["underlying"] for s in snaps} == set(oh.UNDERLYINGS)
    assert all(s["session"] == "2026-12-16" and s["slot_ms"] == ms(et(10)) and s["captured_ms"] >= s["spot_time_ms"] for s in snaps)
    held = rows(db, """SELECT q.*, c.expiry, c.kind FROM option_history_quotes q JOIN option_history_contracts c ON c.id=q.contract_id""")
    assert held and {q["kind"] for q in held} == {"CALL", "PUT"}
    for q in held:
        assert q["bid"] and q["ask"] and q["bid_size"] == 50 and q["ask_size"] == 50 and q["volume"] == 2000 and q["open_interest"] == 5000
        assert q["iv"] == 0.3 and 0.2 <= abs(q["delta"]) <= 0.8 and q["theta"] and q["vega"] and q["gamma"]
        assert abs(q["quote_time_ms"] - snaps[0]["spot_time_ms"]) < 120_000 and q["recv_ts_ms"] >= q["quote_time_ms"]
    assert rows(db, "SELECT quote_rows FROM option_history_datasets WHERE id='schwab'")[0]["quote_rows"] == len(held)

    # A restart in the same slot asks for nothing. The next slot is a new snapshot.
    assert await capture(db, client, clock) == {"status": "ok", "captured": 0, "remaining": 0}
    assert len(market.requests) == 10
    clock.now = et(10, 5, 20)
    assert (await capture(db, client, clock))["captured"] == 10


async def test_a_restart_resumes_the_slot_where_it_stopped(tmp_path, client, market, clock):
    db = database_at(tmp_path)
    market.on_chain = lambda u, body: httpx.Response(500) if u == "NVDA" else body
    assert await capture(db, client, clock) == {"status": "partial", "captured": 9, "remaining": 1}
    assert rows(db, "SELECT underlying, reason, attempts FROM option_history_gaps") == [{"underlying": "NVDA", "reason": "provider_error", "attempts": 1}]
    market.on_chain, before = None, len(market.requests)
    assert await capture(db, client, clock) == {"status": "ok", "captured": 1, "remaining": 0}
    assert [r.url.params["symbol"] for r in market.requests[before:]] == ["NVDA"]


async def test_delayed_and_stale_quotes_are_never_stored(tmp_path, client, market, clock):
    db = database_at(tmp_path)

    def spoil(underlying, body):
        if underlying == "SPY":
            body["underlying"]["delayed"] = True
        elif underlying == "QQQ":
            body["isDelayed"] = True
        elif underlying == "NVDA":
            body["underlying"]["quoteTime"] = ms(et(9, 0))
        else:
            for side in (body["callExpDateMap"], body["putExpDateMap"]):
                for strikes in side.values():
                    for n, options in enumerate(strikes.values()):
                        options[0].update([{"isDelayed": True}, {"quoteTimeInLong": ms(et(15, 59, day=DAY - timedelta(days=1)))},
                                           {"quoteTimeInLong": ms(et(10, 30))}, {}][n % 4])
        return body
    market.on_chain = spoil
    result = await capture(db, client, clock)
    assert result["captured"] == 7
    assert {(g["underlying"], g["reason"]) for g in rows(db, "SELECT * FROM option_history_gaps")} == {
        ("SPY", "delayed"), ("QQQ", "delayed"), ("NVDA", "stale_underlying")}
    lo, hi = ms(et(9, 30)), ms(et(10, 5))
    stored = rows(db, "SELECT quote_time_ms FROM option_history_quotes")
    assert stored and all(lo <= q["quote_time_ms"] <= hi for q in stored)
    assert all(s["dropped"] > 0 for s in rows(db, "SELECT dropped FROM option_history_snapshots"))


@pytest.mark.parametrize("state, reason", [("needs_login", "unauthorized"), ("expired", "unauthorized"), ("unconfigured", "unconfigured")])
async def test_it_fails_closed_without_a_usable_login(tmp_path, clock, state, reason, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    db = database_at(tmp_path)

    class LoggedOut:
        def state(self):
            return state

        def __getattr__(self, name):
            raise AssertionError(f"used {name} while logged out")
    assert await capture(db, LoggedOut(), clock) == {"status": reason, "captured": 0, "remaining": 10}
    assert not rows(db, "SELECT 1 FROM option_history_snapshots")
    assert {g["reason"] for g in rows(db, "SELECT reason FROM option_history_gaps")} == {reason}
    shown = oh.status(db, client=LoggedOut(), now=clock())
    assert shown["health"] == ("unconfigured" if state == "unconfigured" else "login_required") and len(shown["gaps"]) == 10


async def test_a_webull_only_setting_turns_the_recorder_off(tmp_path, client, market, clock, monkeypatch):
    monkeypatch.setenv("INVEST_DATA_SOURCE", "webull")
    assert (await capture(database_at(tmp_path), client, clock))["status"] == "source_disabled"
    assert not market.requests


async def test_selected_contracts_are_quoted_after_they_leave_the_window(tmp_path, client, market, clock):
    db = database_at(tmp_path)
    await capture(db, client, clock)
    tracked = {r["code"]: r["track_until_ms"] for r in rows(db, "SELECT code, track_until_ms FROM option_history_contracts WHERE track_until_ms IS NOT NULL")}
    assert len(tracked) >= 20 and set(tracked.values()) == {ms(et(16, day=EXPIRY))}
    # Three weeks later the chain only lists other expiries, so the picks have to be asked for by name.
    clock.now = et(10, 0, 20, day=date(2027, 1, 6))
    later = date(2027, 2, 19)
    market.rows = lambda u: chain(u, SPOTS[u], clock(), expiry=later)
    market.requests.clear()
    assert (await capture(db, client, clock))["captured"] == 10
    asked = {schwab.compact_symbol(s) for r in market.requests if r.url.path == schwab.QUOTES_PATH for s in r.url.params["symbols"].split(",")}
    assert asked == set(tracked)
    now_held = {r["code"] for r in rows(db, """SELECT c.code FROM option_history_quotes q JOIN option_history_contracts c ON c.id=q.contract_id
                                              JOIN option_history_snapshots s ON s.id=q.snapshot_id WHERE s.slot_ms=?""", ms(et(10, day=date(2027, 1, 6))))}
    assert set(tracked) <= now_held and any(later.strftime("%y%m%d") in c for c in now_held)
    assert all(s["tracked_missing"] == 0 for s in rows(db, "SELECT tracked_missing FROM option_history_snapshots"))


async def test_the_tracked_set_is_capped(tmp_path, client, market, clock, monkeypatch):
    monkeypatch.setattr(oh, "MAX_TRACKED", 1)
    db = database_at(tmp_path)
    await capture(db, client, clock)
    counts = rows(db, "SELECT underlying, COUNT(*) AS n FROM option_history_contracts WHERE track_until_ms IS NOT NULL GROUP BY underlying")
    assert [c["n"] for c in counts] == [1] * 10
    assert {g["reason"] for g in rows(db, "SELECT reason FROM option_history_gaps")} == {"tracking_cap"}


async def test_the_shared_request_budget_keeps_its_headroom(tmp_path, client, market, clock):
    db = database_at(tmp_path)
    client.limiter = schwab.RateLimiter(clock=lambda: clock().timestamp())
    for _ in range(schwab.RATE_LIMIT - oh.REQUEST_HEADROOM - 2):
        client.limiter.reserve()
    clock.sleep = lambda seconds: asyncio.sleep(0)      # no time passes, so nothing leaves the window
    result = await capture(db, client, clock)
    assert result == {"status": "rate_limited", "captured": 2, "remaining": 8} and len(market.requests) == 2


async def test_a_429_ends_the_pass(tmp_path, client, market, clock):
    market.on_chain = lambda u, body: httpx.Response(429)
    assert await capture(database_at(tmp_path), client, clock) == {"status": "rate_limited", "captured": 0, "remaining": 10}
    assert len(market.requests) == 1


async def test_the_disk_cap_stops_new_contracts_before_open_ones(tmp_path, client, market, clock, monkeypatch):
    db = database_at(tmp_path)
    await capture(db, client, clock)
    used = rows(db, "SELECT quote_rows FROM option_history_datasets WHERE id='schwab'")[0]["quote_rows"] * oh.BYTES_PER_QUOTE
    tracked = rows(db, "SELECT COUNT(*) AS n FROM option_history_contracts WHERE track_until_ms IS NOT NULL")[0]["n"]
    clock.now = et(10, 5, 20)
    monkeypatch.setattr(oh, "SELECTION_SHARE", 0.5)          # a synthetic pass is too small for a tenth to hold the open contracts
    monkeypatch.setattr(oh, "cap_bytes", lambda: int(used / 0.7))
    assert (await capture(db, client, clock))["captured"] == 10
    second = rows(db, "SELECT SUM(quotes) AS n FROM option_history_snapshots WHERE slot_ms=?", ms(et(10, 5)))[0]["n"]
    assert second == tracked
    clock.now = et(10, 10, 20)
    monkeypatch.setattr(oh, "cap_bytes", lambda: used)
    market.requests.clear()
    assert await capture(db, client, clock) == {"status": "disk_cap", "captured": 0, "remaining": 10}
    assert not market.requests and oh.status(db, client=client, now=clock())["health"] == "disk_cap"


async def test_no_write_lock_is_held_while_waiting_for_the_network(tmp_path, client, market, clock):
    db = database_at(tmp_path)

    def write(_request):
        with closing(sqlite3.connect(db, timeout=0)) as other, other:
            other.execute("BEGIN IMMEDIATE")
    market.hook = write
    assert (await capture(db, client, clock))["status"] == "ok"


@pytest.mark.parametrize("now", [et(9, 29, 59), et(16, 0, 0), et(12, day=date(2026, 12, 25)), et(12, day=date(2026, 12, 19)),
                                 et(13, 0, 0, day=date(2026, 12, 24))])
async def test_nothing_is_captured_outside_regular_sessions(tmp_path, client, market, now):
    result = await capture(database_at(tmp_path), client, Clock(now))
    assert result["status"] == "closed" and not market.requests


def test_slots_follow_the_exchange_calendar():
    assert oh.session_slots(DAY) == 78 and oh.session_slots(date(2026, 12, 24)) == 42 and oh.session_slots(date(2026, 12, 25)) == 0
    assert oh.slot_at(et(15, 59, 59))[0] == et(15, 55) and oh.slot_at(et(9, 30))[0] == et(9, 30)
    assert oh._next_capture(et(15, 57)) == et(9, 30, 15, day=date(2026, 12, 17))
    assert oh._next_capture(et(12, 58, day=date(2026, 12, 24))) == et(9, 30, 15, day=date(2026, 12, 28))


async def test_the_loop_captures_every_slot_once_and_retries_a_failure(tmp_path, client, market, clock):
    db = database_at(tmp_path)
    clock.now = et(15, 50)
    failed = []

    def once(underlying, body):
        if underlying == "GLD" and not failed:
            failed.append(1)
            return httpx.Response(500)
        return body
    market.on_chain = once
    client.limiter = schwab.RateLimiter(clock=lambda: clock().timestamp())

    async def sleep(seconds):
        if clock.now >= et(16, 30):
            raise asyncio.CancelledError
        await clock.sleep(seconds)
    with pytest.raises(asyncio.CancelledError):
        await oh.run(db, client=client, clock=clock, sleep=sleep)
    slots = rows(db, "SELECT slot_ms, COUNT(*) AS n FROM option_history_snapshots GROUP BY slot_ms ORDER BY slot_ms")
    assert slots == [{"slot_ms": ms(et(15, 50)), "n": 10}, {"slot_ms": ms(et(15, 55)), "n": 10}]


async def test_the_loop_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv(oh.ENABLE_NAME, "0")
    await asyncio.wait_for(oh.run(tmp_path / "never-opened.sqlite3"), 1)


async def test_status_and_coverage_report_what_is_missing(tmp_path, client, market, clock):
    db = database_at(tmp_path)
    await capture(db, client, clock)
    shown = oh.status(db, client=client, now=clock())
    assert shown["health"] == "ok" and shown["session"]["slots_due"] == 7
    assert shown["session"]["symbols"][0]["captured"] == 1 and shown["session"]["symbols"][0]["tracked_contracts"] > 0
    assert "ACCESS" not in json.dumps(shown) and "account" not in json.dumps(shown).lower()
    later = oh.status(db, client=client, now=clock() + timedelta(hours=1))
    assert later["health"] == "stalled"
    seen = oh.coverage(db, "schwab", PROFILE, now=et(18))
    assert seen["sessions"] == 1 and seen["symbols"][0]["expected_slots"] == 78 and seen["symbols"][0]["captured_slots"] == 1
    assert seen["symbols"][0]["incomplete"] == [{"date": "2026-12-16", "captured": 1, "expected": 78}]
    with pytest.raises(oh.OptionHistoryError) as error:
        oh.coverage(db, "oh_" + "0" * 32, PROFILE)
    assert error.value.status == 404


# ------------------------------------------------------------------------------------------- import

def csv_text(rows_, **changes):
    out = io.StringIO()
    names = [*oh.REQUIRED, "iv", "delta", "quote_type", "delayed"]
    writer = csv.DictWriter(out, names, extrasaction="ignore")
    writer.writeheader()
    for at, underlying, spot, q in rows_:
        line = dict(snapshot_time=at.isoformat(), underlying=underlying, underlying_bid=spot - 0.01, underlying_ask=spot + 0.01,
                    underlying_time=(at - timedelta(seconds=1)).isoformat(), quote_time=(at - timedelta(seconds=1)).isoformat(), quote_type="nbbo",
                    iv=q["imp_vol"], **{k: q[k] for k in ("symbol", "bid", "ask", "bid_size", "ask_size", "volume", "open_interest", "delta")})
        writer.writerow({**line, **changes})
    return out.getvalue()


def lines(at=et(10), underlying="SPY", spot=600.0):
    return [(at, underlying, spot, q) for q in chain(underlying, spot, at)]


def load(db, text, profile=PROFILE, **changes):
    options = dict(name="Vendor data", vendor="Example Data", license_ref="Invoice 1", license_confirmed=True, now=datetime(2026, 12, 20, tzinfo=UTC))
    return oh.import_csv(db, profile, text, **{**options, **changes})


def test_a_licensed_file_is_stored_apart_from_the_recorder(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    db = database_at(tmp_path)
    text = csv_text([*lines(), *lines(et(10, 1)), *lines(et(10, 5)), *lines(et(8))])
    out = load(db, text)
    assert out["snapshots"] == 2 and out["thinned_snapshots"] == 1 and out["outside_session"] == 30 and out["quotes"] == 60 and not out["duplicates"]
    again = load(db, csv_text([*lines(et(10, 5)), *lines(et(10, 10))]), dataset_id=out["dataset_id"])
    assert again["snapshots"] == 1 and again["duplicates"] == 30
    assert [d["quote_rows"] for d in oh.datasets(db, PROFILE)] == [0, 90]
    assert oh.coverage(db, out["dataset_id"], PROFILE, now=et(18))["symbols"][0]["captured_slots"] == 3
    with transaction(db) as connection:
        connection.execute("INSERT INTO workstation_profiles VALUES (?, 'Other', '👤', '')", (OTHER,))
    assert [d["id"] for d in oh.datasets(db, OTHER)] == ["schwab"]
    for call in (lambda: oh.coverage(db, out["dataset_id"], OTHER), lambda: load(db, text, OTHER, dataset_id=out["dataset_id"]),
                 lambda: load(db, text, dataset_id="schwab")):
        with pytest.raises(oh.OptionHistoryError) as error:
            call()
        assert error.value.status == 404
    assert not oh.delete_dataset(db, out["dataset_id"], OTHER) and not oh.delete_dataset(db, "schwab", PROFILE)
    assert oh.delete_dataset(db, out["dataset_id"], PROFILE)
    assert not rows(db, "SELECT 1 FROM option_history_snapshots") and not rows(db, "SELECT 1 FROM option_history_quotes")


@pytest.mark.parametrize("changes, reason", [
    ({"quote_type": "model"}, "not quotes"), ({"quote_type": "theoretical"}, "not quotes"), ({"delayed": "true"}, "Delayed"),
    ({"quote_time": "2026-12-16T10:00:00"}, "offset"), ({"quote_time": et(10, 1).isoformat()}, "after its own"),
    ({"underlying_time": et(10, 1).isoformat()}, "after its own"), ({"snapshot_time": "2027-03-01T10:00:00-05:00"}, "future"),
    ({"bid": "-1"}, "out of range"), ({"ask": "nan"}, "out of range"), ({"bid_size": ""}, "missing"), ({"volume": "1.5"}, "out of range"),
    ({"symbol": "SPY"}, "OSI"), ({"underlying": "QQQ"}, "does not belong"), ({"underlying_ask": "1"}, "crossed"), ({"delta": "3"}, "out of range"),
    ({"symbol": code("SPY", "CALL", 600)}, "twice"),
])
def test_one_bad_row_refuses_the_whole_file(tmp_path, changes, reason):
    db = database_at(tmp_path)
    with pytest.raises(oh.OptionHistoryError) as error:
        load(db, csv_text(lines()[:3], **changes))
    assert reason in error.value.rows[0]["reason"] and error.value.rows[0]["row"] >= 2
    assert not rows(db, "SELECT 1 FROM option_history_snapshots") and len(oh.datasets(db, PROFILE)) == 1


def test_the_file_shape_licence_and_size_are_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    db, text = database_at(tmp_path), csv_text(lines())
    with pytest.raises(oh.OptionHistoryError, match="licence"):
        load(db, text, license_confirmed=False)
    with pytest.raises(oh.OptionHistoryError, match="no column named"):
        load(db, text.replace("quote_time", "when", 1))
    with pytest.raises(oh.OptionHistoryError, match="unknown"):
        load(db, text.replace("quote_type", "account", 1))
    with patch.object(oh, "MAX_IMPORT_ROWS", 5), pytest.raises(oh.OptionHistoryError, match="more than 5 rows"):
        load(db, text)
    with patch.object(oh, "MAX_IMPORT_CHARS", 5), pytest.raises(oh.OptionHistoryError) as error:
        load(db, text)
    assert error.value.status == 413
    with patch.object(oh, "cap_bytes", lambda: 100), pytest.raises(oh.OptionHistoryError, match="storage limit"):
        load(db, text)
    assert len(oh.datasets(db, PROFILE)) == 1


def test_a_failed_import_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    db = database_at(tmp_path)
    with patch.object(oh, "_add_quotes", side_effect=sqlite3.OperationalError("disk I/O error")), pytest.raises(sqlite3.OperationalError):
        load(db, csv_text(lines()))
    assert len(oh.datasets(db, PROFILE)) == 1 and not rows(db, "SELECT 1 FROM option_history_snapshots")


def test_imports_leave_the_last_tenth_of_the_cap_to_the_recorder(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    db, text = database_at(tmp_path), csv_text(lines())             # 30 quotes
    monkeypatch.setattr(oh, "cap_bytes", lambda: 31 * oh.BYTES_PER_QUOTE)
    with pytest.raises(oh.OptionHistoryError, match="storage limit"):
        load(db, text)
    monkeypatch.setattr(oh, "cap_bytes", lambda: 34 * oh.BYTES_PER_QUOTE)
    assert load(db, text)["quotes"] == 30


def test_one_import_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    db, answers, parse = database_at(tmp_path), [], oh._parse_csv

    def second(*args):
        if not answers:
            answers.append(None)
            with pytest.raises(oh.OptionHistoryError, match="Another import") as error:
                load(db, csv_text(lines()))
            answers.append(error.value.status)
        return parse(*args)
    with patch.object(oh, "_parse_csv", second):
        assert load(db, csv_text(lines()))["quotes"] == 30
    assert answers == [None, 409] and load(db, csv_text(lines()))["quotes"] == 30         # free again afterwards


def test_writes_are_bounded_by_rows_even_for_one_large_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(oh, "WRITE_ROWS", 7)
    db, sizes, real = database_at(tmp_path), [], oh.transaction

    @contextmanager
    def watched(path):
        with real(path) as connection:
            count = "SELECT COUNT(*) FROM option_history_quotes"
            before = connection.execute(count).fetchone()[0]
            yield connection
            sizes.append(abs(connection.execute(count).fetchone()[0] - before))
    monkeypatch.setattr(oh, "transaction", watched)
    out = load(db, csv_text([*lines(), *lines(et(10, 5))]))
    assert (out["snapshots"], out["quotes"], out["duplicates"]) == (2, 60, 0)
    assert [s["quotes"] for s in rows(db, "SELECT quotes FROM option_history_snapshots")] == [30, 30] and max(sizes) == 7
    again = load(db, csv_text([*lines(), *lines(et(10, 10))]), dataset_id=out["dataset_id"])
    assert (again["snapshots"], again["quotes"], again["duplicates"]) == (1, 30, 30) and oh.datasets(db, PROFILE)[1]["quote_rows"] == 90
    assert oh.delete_dataset(db, out["dataset_id"], PROFILE) and max(sizes) == 7 and not rows(db, "SELECT 1 FROM option_history_quotes")


def test_an_addition_that_runs_out_of_space_takes_back_only_its_own_quotes(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(oh, "WRITE_ROWS", 10)
    db = database_at(tmp_path)
    made = load(db, csv_text(lines()[:12]))["dataset_id"]           # part of one snapshot
    before = rows(db, "SELECT * FROM option_history_quotes ORDER BY snapshot_id, contract_id"), rows(db, "SELECT * FROM option_history_snapshots"), oh.datasets(db, PROFILE)
    calls, real = [], oh._import_room

    def room(connection, path, quotes):         # the recorder fills the space after the third write
        calls.append(quotes)
        return len(calls) <= 4 and real(connection, path, quotes)
    with patch.object(oh, "_import_room", room), pytest.raises(oh.OptionHistoryError, match="storage limit"):
        load(db, csv_text([*lines(), *lines(et(10, 5))]), dataset_id=made)
    assert calls == [60, 10, 10, 10, 10]
    assert (rows(db, "SELECT * FROM option_history_quotes ORDER BY snapshot_id, contract_id"), rows(db, "SELECT * FROM option_history_snapshots"), oh.datasets(db, PROFILE)) == before


def test_a_dataset_deleted_during_its_import_ends_the_import(tmp_path, monkeypatch):
    monkeypatch.setattr(oh, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(oh, "WRITE_ROWS", 10)
    db, real = database_at(tmp_path), oh._import_room
    calls = []

    def room(connection, path, quotes):
        calls.append(quotes)
        return real(connection, path, quotes)

    def pause(_seconds):
        if len(calls) == 2:
            calls.append("deleted")
            oh.delete_dataset(db, oh.datasets(db, PROFILE)[1]["id"], PROFILE)
    with patch.object(oh, "_import_room", room), patch.object(oh.time, "sleep", pause), pytest.raises(oh.OptionHistoryError, match="deleted during"):
        load(db, csv_text(lines()))
    assert len(oh.datasets(db, PROFILE)) == 1 and not rows(db, "SELECT 1 FROM option_history_quotes")


async def test_the_recorder_judges_the_cap_again_when_it_writes(tmp_path, client, market, clock, monkeypatch):
    """An import can use the space between the plan of a slot and its writes."""
    db = database_at(tmp_path)
    await capture(db, client, clock)
    used = rows(db, "SELECT quote_rows FROM option_history_datasets WHERE id='schwab'")[0]["quote_rows"] * oh.BYTES_PER_QUOTE
    tracked = rows(db, "SELECT COUNT(*) AS n FROM option_history_contracts WHERE track_until_ms IS NOT NULL")[0]["n"]
    clock.now = et(10, 5, 20)
    monkeypatch.setattr(oh, "_plan_slot", lambda *args, plan=oh._plan_slot: (*plan(*args)[:2], "ok"))        # planned before the import
    monkeypatch.setattr(oh, "SELECTION_SHARE", 0.5)          # a synthetic pass is too small for a tenth to hold the open contracts
    monkeypatch.setattr(oh, "cap_bytes", lambda: int(used / 0.7))
    assert (await capture(db, client, clock))["captured"] == 10
    assert rows(db, "SELECT SUM(quotes) AS n FROM option_history_snapshots WHERE slot_ms=?", ms(et(10, 5)))[0]["n"] == tracked
    clock.now = et(10, 10, 20)
    monkeypatch.setattr(oh, "cap_bytes", lambda: used)
    assert (await capture(db, client, clock))["captured"] == 0
    assert "disk_cap" in {g["reason"] for g in rows(db, "SELECT reason FROM option_history_gaps")}


# ------------------------------------------------------------------------------------------- schema

def test_v23_is_additive_and_keeps_v22_rows(tmp_path):
    path = tmp_path / "upgrade.sqlite3"
    with patch.object(database, "SCHEMA_VERSION", 22):
        database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("""INSERT INTO sim_experiments (id, profile_id, name, mode, granularity, interval, config_json, status, created_at)
                              VALUES ('sim_1', ?, 'Kept', 'options_sim', 'multi_day', '1d', '{}', 'completed', '2026-12-01')""", (PROFILE,))
        before = dict(connection.execute("SELECT name, sql FROM sqlite_master").fetchall())
    database.migrate_database(path)
    database.migrate_database(path)
    with closing(sqlite3.connect(path)) as connection:
        after = dict(connection.execute("SELECT name, sql FROM sqlite_master").fetchall())
        assert connection.execute("SELECT name FROM sim_experiments").fetchall() == [("Kept",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    arena = before.pop("arena_experiments")
    assert after["arena_experiments"].replace(", profile_id TEXT REFERENCES workstation_profiles(id)", "") == arena
    assert before.items() <= after.items()
    added = {name.removeprefix("sqlite_autoindex_") for name in after.keys() - before.keys() - {"arena_experiments"}}
    assert {"option_history_snapshots", "corp_action_events"} <= added
    assert all(name.startswith(("option_history_", "corp_action_", "arena_", "spy_", "sim_")) for name in added)
