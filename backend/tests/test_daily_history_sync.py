"""Offline unit tests for automated out-of-band Schwab 1d history sync and Multi-Sleeve readiness."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest

from backend import daily_history_sync as dhs, history, paper, paper_automation as pa, schwab, universe
from backend.timeframes import session_bounds


def _make_daily_bars(symbol: str, start_day: date, end_day: date) -> list[dict]:
    out = []
    day = start_day
    price = 100.0
    while day <= end_day:
        if session_bounds(day) is not None:
            ts_ms = history._midnight_et_ms(day)
            out.append({
                "symbol": symbol, "interval": "1d", "ts_ms": ts_ms,
                "open": price, "high": price + 1.0, "low": price - 1.0, "close": price + 0.5,
                "volume": 1_000_000.0, "vwap": None, "trades": None,
                "session": "regular", "source": "schwab", "adjusted": True,
            })
            price += 0.25
        day += timedelta(days=1)
    return out


def test_latest_settled_session_date_respects_holidays_and_settle_window():
    # Monday Dec 28 at 11:50 ET (before 16:00 close + 3h settle) -> prior settled session is Thu Dec 24 (Dec 25 holiday)
    assert dhs.latest_settled_session_date(datetime(2026, 12, 28, 16, 50, tzinfo=UTC)) == date(2026, 12, 24)
    # Monday Dec 28 at 19:05 ET (after 16:00 close + 3h settle) -> Mon Dec 28 is settled
    assert dhs.latest_settled_session_date(datetime(2026, 12, 29, 0, 5, tzinfo=UTC)) == date(2026, 12, 28)
    # Christmas Eve Dec 24 early close 13:00 ET + 3h settle = 16:00 ET (21:00 UTC)
    assert dhs.latest_settled_session_date(datetime(2026, 12, 24, 20, 30, tzinfo=UTC)) == date(2026, 12, 23)
    assert dhs.latest_settled_session_date(datetime(2026, 12, 24, 21, 5, tzinfo=UTC)) == date(2026, 12, 24)
    # Weekend Saturday Dec 26 -> Thu Dec 24
    assert dhs.latest_settled_session_date(datetime(2026, 12, 26, 15, 0, tzinfo=UTC)) == date(2026, 12, 24)


def test_required_daily_symbols_includes_multi_sleeve_references_and_ignores_stopped(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    state = pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "NVDA"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    run_id = state["run"]["id"]

    symbols = dhs.required_daily_symbols(temp_db)
    assert symbols[0] == "SPY"
    assert set(universe.SECTOR_ETFS).issubset(symbols)
    assert {"SGOV", "SHY", "AAPL", "NVDA"}.issubset(symbols)
    assert len(symbols) == len(set(symbols))

    pa.stop_automation(temp_db, run_id)
    assert dhs.required_daily_symbols(temp_db) == []


def test_weekend_coverage_gap_does_not_trigger_redundant_fetch(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["SPY"], symbol="SPY", horizon="multi_sleeve", news_mode="off"))
    now_mon = datetime(2026, 12, 28, 16, 50, tzinfo=UTC)
    latest_day, start_ms, target_end_ms = dhs.sync_window(now_mon)
    assert latest_day == date(2026, 12, 24)

    bars = _make_daily_bars("SPY", date(2025, 10, 1), date(2026, 12, 24))
    history.store_fetch(
        temp_db, "SPY", "1d", "schwab", bars,
        (history._midnight_et_ms(date(2025, 10, 1)), history._midnight_et_ms(date(2026, 12, 26))),
        int(now_mon.timestamp() * 1000),
    )
    assert dhs.symbol_needs_sync(temp_db, "SPY", start_ms, target_end_ms, latest_day) is False
    assert dhs.symbol_needs_sync(temp_db, "XLK", start_ms, target_end_ms, latest_day) is True


def test_sync_once_backfills_missing_and_skips_cached_on_second_pass(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    now_mon = datetime(2026, 12, 28, 16, 50, tzinfo=UTC)
    calls = []

    async def fake_get_history(symbol, interval, start, end, source="schwab", *, db_path=None, refresh=False, now=None, schwab_client=None):
        calls.append((symbol, interval, start, end, refresh))
        bars = _make_daily_bars(symbol, history._et(start).date(), history._et(end - 1).date())
        history.store_fetch(db_path, symbol, interval, source, bars, (start, end), now)
        return {
            "status": "ok",
            "bars": bars,
            "sources": {"schwab": {"status": "ok", "requests": 1, "bars_fetched": len(bars), "fetched_ranges": [[start, end]]}},
        }

    first = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0))
    assert first["status"] == "ok"
    assert first["synced"] == first["total"]
    assert first["remaining"] == 0
    assert first["failed"] == 0
    assert len(calls) == first["total"]

    # Second pass with no new settled session makes ZERO Schwab requests.
    calls.clear()
    second = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0))
    assert second["status"] == "ok"
    assert second["synced"] == 0
    assert second["already_cached"] == second["total"]
    assert calls == []

    # After Monday Dec 28 settles (19:05 ET), only the incremental gap is fetched and lands Dec 28's bar.
    now_eve = datetime(2026, 12, 29, 0, 5, tzinfo=UTC)
    third = asyncio.run(dhs.sync_once(temp_db, now=now_eve, get_history_fn=fake_get_history, pace_seconds=0))
    assert third["as_of"] == "2026-12-28"
    assert third["synced"] == third["total"]
    assert third["failed"] == 0
    assert len(calls) == third["total"]


def test_truncated_schwab_response_does_not_falsely_cover_latest_close_and_repairs(temp_db, monkeypatch):
    """If Schwab returns bars up to Dec 23 for a range ending Dec 25, sync detects the missing Dec 24 bar
    and repairs it with a targeted refresh once cooldown expires."""
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    now_mon = datetime(2026, 12, 28, 16, 50, tzinfo=UTC)
    cooldowns = {}
    t = [1000.0]
    aapl_calls = []
    truncated = [True]

    async def fake_get_history(symbol, interval, start, end, source="schwab", *, db_path=None, refresh=False, now=None, schwab_client=None):
        if symbol == "AAPL":
            aapl_calls.append((start, end, refresh))
            end_day = date(2026, 12, 23) if truncated[0] else date(2026, 12, 24)
        else:
            end_day = date(2026, 12, 24)
        bars = _make_daily_bars(symbol, history._et(start).date(), end_day)
        # Simulates history._schwab_covered marking the whole [start, end) range covered even though Dec 24 is absent.
        history.store_fetch(db_path, symbol, interval, source, bars, (start, end), now)
        return {"status": "ok", "bars": bars, "sources": {"schwab": {"status": "ok", "requests": 1, "bars_fetched": len(bars), "fetched_ranges": [[start, end]]}}}

    first = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0, cooldowns=cooldowns, clock=lambda: t[0]))
    assert first["failed"] == 1
    assert first["remaining"] == 1
    assert aapl_calls[-1][2] is False

    # After cooldown expires, sync_once runs a targeted 1-day refresh=True and repairs AAPL.
    truncated[0] = False
    t[0] += dhs.RETRY_COOLDOWN_SECONDS + 1
    second = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0, cooldowns=cooldowns, clock=lambda: t[0]))
    assert second["synced"] == 1
    assert second["failed"] == 0
    assert second["remaining"] == 0
    assert aapl_calls[-1][2] is True


@pytest.mark.parametrize("degraded", ["unauthorized", "unconfigured", "rate_limited"])
def test_sync_once_stops_pass_immediately_on_provider_stop(temp_db, monkeypatch, degraded):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "NVDA"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    now_mon = datetime(2026, 12, 28, 16, 50, tzinfo=UTC)
    calls = []

    async def fake_get_history(symbol, interval, start, end, **kwargs):
        calls.append(symbol)
        return {"status": "unavailable", "bars": [], "sources": {"schwab": {"status": degraded, "requests": 1}}}

    result = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0))
    assert result["status"] == degraded
    assert len(calls) == 1
    assert result["remaining"] == result["total"]


def test_sync_once_aborts_pass_on_provider_5xx_or_token_error(temp_db, monkeypatch):
    """A 503 or OAuth token failure must stop the pass immediately rather than burning 37 requests."""
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "NVDA"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    now_mon = datetime(2026, 12, 28, 16, 50, tzinfo=UTC)
    calls = []

    async def fake_get_history(symbol, interval, start, end, **kwargs):
        calls.append(symbol)
        return {"status": "unavailable", "bars": [], "sources": {
            "schwab": {"status": "error", "http_status": 503, "requests": 1, "message": "Schwab token request failed."}
        }}

    result = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0))
    assert result["status"] == "provider_error"
    assert len(calls) == 1
    assert result["remaining"] == result["total"]


def test_schwab_market_data_token_refresh_respects_live_reserve(tmp_path, monkeypatch):
    """A market-data request triggering an OAuth refresh must not consume the live-automation reserve."""
    token_file = tmp_path / "schwab-token.json"
    now = 1_700_000_000.0
    schwab.write_token_file(token_file, {
        "access_token": "expired", "refresh_token": "ref",
        "access_expires_at": now - 10, "refresh_issued_at": now - 100, "refresh_expires_at": now + 86400,
    })
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "cid")
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "csec")
    limiter = schwab.RateLimiter(limit=10, window=60.0, clock=lambda: now)
    limiter.kept = 6
    # Fill all 4 non-reserved slots; 6 reserved slots remain for LIVE orders only.
    for _ in range(4):
        assert limiter.reserve() == 0.0
    client = schwab.SchwabClient(path=token_file, clock=lambda: now)
    client.limiter = limiter
    # Market-data request must fail with 429 BEFORE spending any reserved slot on _token_request.
    with pytest.raises(schwab.SchwabError) as err:
        asyncio.run(client.request("GET", "/marketdata/v1/pricehistory", params={"symbol": "SPY"}))
    assert err.value.status == 429
    assert len(limiter._hits) == 4


def test_schwab_priority_refresh_and_single_flight_overlap(tmp_path, monkeypatch):
    """(1) Saturated reserve: background leave=6 gets 429 before creating _inflight so priority leave=0 succeeds.
    (2) Overlapping admitted refresh: priority leave=0 joins the single in-flight refresh with 1 HTTP token call."""
    token_file = tmp_path / "schwab-token.json"
    now = 1_700_000_000.0
    schwab.write_token_file(token_file, {
        "access_token": "expired", "refresh_token": "ref",
        "access_expires_at": now - 10, "refresh_issued_at": now - 100, "refresh_expires_at": now + 86400,
    })
    monkeypatch.setenv("SCHWAB_CLIENT_ID", "cid")
    monkeypatch.setenv("SCHWAB_CLIENT_SECRET", "csec")
    limiter = schwab.RateLimiter(limit=10, window=60.0, clock=lambda: now)
    limiter.kept = 6
    for _ in range(4):
        assert limiter.reserve() == 0.0
    client = schwab.SchwabClient(path=token_file, clock=lambda: now)
    client.limiter = limiter
    token_calls = []

    async def fake_token_request(form, *, admitted=False):
        token_calls.append((form["refresh_token"], admitted))
        if not admitted:
            await client.limiter.acquire()
        return {"access_token": "fresh-priority-token", "refresh_token": "ref-2", "expires_in": 1800}

    monkeypatch.setattr(client, "_token_request", fake_token_request)

    async def exercise_saturated():
        bg = asyncio.create_task(client.access_token(leave=6))
        prio = asyncio.create_task(client.access_token(leave=0))
        with pytest.raises(schwab.SchwabError) as err:
            await bg
        assert err.value.status == 429
        assert await prio == "fresh-priority-token"
        assert len(token_calls) == 1
        await client.aclose()

    asyncio.run(exercise_saturated())

    # Part 2: when a refresh is already admitted and in flight over HTTP, a priority caller joins it (1 HTTP call).
    schwab.write_token_file(token_file, {
        "access_token": "expired2", "refresh_token": "ref-rot",
        "access_expires_at": now - 10, "refresh_issued_at": now - 100, "refresh_expires_at": now + 86400,
    })
    limiter2 = schwab.RateLimiter(limit=10, window=60.0, clock=lambda: now)
    limiter2.kept = 6
    client2 = schwab.SchwabClient(path=token_file, clock=lambda: now)
    client2.limiter = limiter2
    overlap_calls = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_token_request(form, *, admitted=False):
        overlap_calls.append(form["refresh_token"])
        entered.set()
        await release.wait()
        return {"access_token": "shared-rotated-token", "refresh_token": "ref-rot-2", "expires_in": 1800}

    monkeypatch.setattr(client2, "_token_request", slow_token_request)

    async def exercise_overlap():
        bg = asyncio.create_task(client2.access_token(leave=6))
        await entered.wait()
        prio = asyncio.create_task(client2.access_token(leave=0))
        await asyncio.sleep(0.01)
        release.set()
        assert await bg == "shared-rotated-token"
        assert await prio == "shared-rotated-token"
        assert overlap_calls == ["ref-rot"]
        await client2.aclose()

    asyncio.run(exercise_overlap())


def test_sync_once_applies_per_symbol_cooldown_on_isolated_error_and_continues(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    now_mon = datetime(2026, 12, 28, 16, 50, tzinfo=UTC)
    cooldowns = {}
    t = [1000.0]
    calls = []

    async def fake_get_history(symbol, interval, start, end, source="schwab", *, db_path=None, refresh=False, now=None, schwab_client=None):
        calls.append(symbol)
        if symbol == "AAPL":
            return {"status": "unavailable", "bars": [], "sources": {"schwab": {"status": "error", "http_status": 400, "requests": 1, "message": "Invalid symbol"}}}
        bars = _make_daily_bars(symbol, history._et(start).date(), date(2026, 12, 24))
        history.store_fetch(db_path, symbol, interval, source, bars, (start, end), now)
        return {"status": "ok", "bars": bars, "sources": {"schwab": {"status": "ok", "requests": 1, "bars_fetched": len(bars), "fetched_ranges": [[start, end]]}}}

    first = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0, cooldowns=cooldowns, clock=lambda: t[0]))
    assert first["failed"] == 1
    assert first["synced"] == first["total"] - 1
    assert first["remaining"] == 1

    calls.clear()
    second = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0, cooldowns=cooldowns, clock=lambda: t[0] + 30))
    assert calls == []
    assert second["remaining"] == 1

    t[0] += dhs.RETRY_COOLDOWN_SECONDS + 1
    third = asyncio.run(dhs.sync_once(temp_db, now=now_mon, get_history_fn=fake_get_history, pace_seconds=0, cooldowns=cooldowns, clock=lambda: t[0]))
    assert calls == ["AAPL"]
    assert third["failed"] == 1


def test_multi_sleeve_readiness_dedupes_dates_and_anchors_after_close(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    now_pre = datetime(2026, 12, 28, 13, 0, tzinfo=UTC)  # Mon Dec 28 08:00 ET (before 09:30 open)
    state = pa.start_automation(temp_db, pa.AutomationStart(
        symbols=["AAPL", "SPY"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"))
    run_id = state["run"]["id"]
    with paper.transaction(temp_db) as c:
        c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", ("2026-12-28T05:14:48+00:00", run_id))
        # Insert 70 duplicate timestamps on the SAME day for AAPL: must NOT count as 68 distinct sessions.
        base = history._midnight_et_ms(date(2026, 12, 24))
        c.executemany(
            """INSERT INTO history_bars (symbol,interval,ts_ms,source,open,high,low,close,volume,session,adjusted,fetched_at_ms)
               VALUES ('AAPL','1d',?,'schwab',100,101,99,100,1000,'regular',1,1)""",
            [(base + i * 1000,) for i in range(70)],
        )

    with pa._reader(temp_db) as c:
        run = pa._run(c, run_id)
        before = dhs.multi_sleeve_readiness(c, run, now=now_pre)
    assert before["as_of"] == "2026-12-24"
    assert before["evaluated_today"] is False
    assert before["next_allocation_at"] == "2026-12-28T14:33:00.000000+00:00"
    assert "AAPL" in before["daily_history"]["missing"]
    assert "XLK" in before["daily_history"]["references_missing"]

    # Seed real distinct daily history through Dec 24.
    start_day = date(2025, 11, 1)
    for sym in dhs.required_daily_symbols(temp_db):
        bars = _make_daily_bars(sym, start_day, date(2026, 12, 24))
        history.store_fetch(
            temp_db, sym, "1d", "schwab", bars,
            (history._midnight_et_ms(start_day), history._midnight_et_ms(date(2026, 12, 25))),
            int(now_pre.timestamp() * 1000),
        )
    with pa._reader(temp_db) as c:
        run = pa._run(c, run_id)
        after = dhs.multi_sleeve_readiness(c, run, now=now_pre)
    assert after["daily_history"]["ready"] == 2
    assert after["daily_history"]["missing"] == []
    assert after["daily_history"]["references_missing"] == []

    # After Mon Dec 28 closes (17:00 ET = 22:00 UTC), readiness anchors to 2026-12-28 (Tuesday's input)
    # and points next_allocation_at to Tuesday Dec 29 09:33 ET.
    now_post = datetime(2026, 12, 28, 22, 0, tzinfo=UTC)
    with pa._reader(temp_db) as c:
        run = pa._run(c, run_id)
        evening = dhs.multi_sleeve_readiness(c, run, now=now_post)
    assert evening["as_of"] == "2026-12-28"
    assert evening["next_allocation_at"] == "2026-12-29T14:33:00.000000+00:00"
    assert set(evening["daily_history"]["missing"]) == {"AAPL", "SPY"}


def test_run_loop_wakes_on_start_honors_rate_backoff_and_drains_history(temp_db, monkeypatch):
    monkeypatch.delenv("INVEST_DISABLE_OVERNIGHT", raising=False)
    monkeypatch.delenv(dhs.ENABLE_NAME, raising=False)

    async def exercise():
        passes = []
        mode = ["ok"]
        second_pass = asyncio.Event()
        fake_clock = [100.0]

        async def fake_sync(symbol, interval, start, end, source="schwab", *, db_path=None, refresh=False, now=None, schwab_client=None):
            passes.append(symbol)
            if mode[0] == "rate_limited":
                return {"status": "unavailable", "bars": [], "sources": {"schwab": {"status": "rate_limited", "requests": 1}}}
            bars = _make_daily_bars(symbol, history._et(start).date(), history._et(end - 1).date())
            history.store_fetch(db_path, symbol, interval, source, bars, (start, end), now)
            if len(passes) >= 1:
                second_pass.set()
            return {"status": "ok", "bars": bars, "sources": {"schwab": {"status": "ok", "requests": 1, "bars_fetched": len(bars), "fetched_ranges": [[start, end]]}}}

        task = asyncio.create_task(dhs.run(
            temp_db, idle_seconds=3600, retry_seconds=3600, pace_seconds=0,
            rate_limit_backoff=60.0, get_history_fn=fake_sync, clock=lambda: fake_clock[0],
        ))
        try:
            await asyncio.sleep(0.05)
            assert passes == []
            # Trigger rate_limited on start, then verify a second wake() does NOT bypass the 60s backoff.
            mode[0] = "rate_limited"
            await asyncio.to_thread(
                pa.start_automation, temp_db,
                pa.AutomationStart(symbols=["AAPL"], symbol="AAPL", horizon="multi_sleeve", news_mode="off"),
            )
            await asyncio.sleep(0.05)
            assert len(passes) == 1
            dhs.wake()
            await asyncio.sleep(0.05)
            assert len(passes) == 1  # backoff honored!

            # Advance clock past backoff and switch back to ok: wake now completes sync.
            mode[0] = "ok"
            fake_clock[0] += 61.0
            dhs.wake()
            await asyncio.wait_for(second_pass.wait(), timeout=2.0)
            assert "SPY" in passes
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(exercise())


def test_history_drain_cancels_shielded_inflight_fetch():
    async def exercise():
        started = asyncio.Event()
        cancelled = []

        async def slow_fetch():
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        caller = asyncio.create_task(history._coalesced(("drain-test",), slow_fetch))
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert cancelled == []  # shielded task still running until drained
        assert await history.drain(timeout=2.0) is True
        assert cancelled == [True]

    asyncio.run(exercise())
