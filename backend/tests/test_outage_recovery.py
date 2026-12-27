"""Outages longer than a day and failed startup recovery (X2: C9, G21). Temporary databases, no network."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from backend import paper_automation as pa, run_pause, standing
from backend.automation_engine import EntryEngine
from backend.paper import transaction
from backend.tests.test_auto_horizon_and_overnight import _fresh_db

MONDAY = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)    # 10:00 ET


@pytest.fixture
def db(tmp_path):
    return _fresh_db(tmp_path)


def start(db, horizon="scalp", interval="1m", began=MONDAY - timedelta(days=5)):
    run = pa.start_automation(db, pa.AutomationStart(legacy_mode=True, symbol="SPY", book="live", mode="ema", horizon=horizon,
                                                     interval=interval, allow_overnight=horizon == "swing"))["run"]["id"]
    with transaction(db) as c:
        c.execute("UPDATE paper_automation_runs SET started_at=? WHERE id=?", (began.isoformat(), run))
    standing.arm(db)
    return run


def row(db, run):
    with pa._reader(db) as c:
        return dict(pa._run(c, run))


def test_multi_day_outage_pauses_a_standing_run_before_any_entry(db):
    run = start(db)
    run_pause.beat(db, MONDAY)
    friday = MONDAY + timedelta(days=4)
    assert EntryEngine(db).recover(now=friday) == [(run, "not_feasible")]
    assert row(db, run)["paused_by"] == "system" and "Backend was down for 4 d" in row(db, run)["pause_reason"]


def test_outage_ending_outside_market_hours_is_still_checked(db):
    run = start(db, "swing", "1d")
    run_pause.beat(db, MONDAY)
    with transaction(db) as c:
        c.execute("INSERT INTO sandbox_book VALUES ('live','other-link','{}')")
    evening = MONDAY.replace(hour=23) + timedelta(days=1)
    assert EntryEngine(db).recover(now=evening) == [(run, "not_feasible")]
    assert "Webull paper link changed" in row(db, run)["pause_reason"]


def test_a_night_without_missed_market_time_is_a_normal_break(db):
    run = start(db)
    run_pause.beat(db, MONDAY.replace(hour=22))
    assert EntryEngine(db).recover(now=MONDAY.replace(hour=13) + timedelta(days=1)) == []
    assert row(db, run)["paused_at"] is None


def test_equity_loss_during_a_long_outage_is_reported(db):
    run = start(db, "swing", "1d")
    run_pause.beat(db, MONDAY)
    with transaction(db) as c:
        c.execute("UPDATE paper_accounts SET cash='500' WHERE id='live'")
    later = MONDAY + timedelta(days=2)
    assert EntryEngine(db).recover(now=later) == [(run, "feasible_with_changes")]
    with pa._reader(db) as c:
        [event] = run_pause.events(c, run)
    assert any("Equity changed -50.0%" in change for change in event["changes"])


def test_pre_open_check_sees_a_link_that_changed_while_the_engine_kept_running(db):
    run = start(db)
    run_pause.beat(db, MONDAY)
    with transaction(db) as c:
        c.execute("INSERT INTO sandbox_book VALUES ('live','other-link','{}')")
    tuesday = MONDAY.replace(hour=14, minute=15) + timedelta(days=1)
    run_pause.beat(db, tuesday - timedelta(minutes=1))       # a heartbeat does not approve the new destination
    standing.checkpoint(db, tuesday)
    assert "Webull paper link changed" in (row(db, run)["pause_reason"] or "")


def test_a_recovery_pause_that_cannot_be_saved_is_checked_again_after_a_restart(db):
    run = start(db)
    run_pause.beat(db, MONDAY)
    later = MONDAY + timedelta(days=2)
    with patch.object(run_pause, "_RECOVERY_BLOCKED", set()), \
            patch.object(run_pause, "pause", side_effect=OSError("disk busy")):
        assert EntryEngine(db).recover(later) is None                  # retried by the engine, not settled
        assert run_pause.recovery_blocks_entries(db, run)
    assert run_pause.last_beat(db) == MONDAY                           # the original checkpoint is what survives
    with patch.object(run_pause, "_RECOVERY_BLOCKED", set()):          # a new process
        assert EntryEngine(db).recover(later + timedelta(seconds=10)) == [(run, "not_feasible")]
    assert row(db, run)["paused_by"] == "system"
    assert run_pause.last_beat(db) == later + timedelta(seconds=10)


def test_failed_startup_recovery_blocks_entries_then_retries_until_it_passes(db):
    run = start(db)
    run_pause.beat(db, datetime.now(UTC))
    engine, naps, passes = EntryEngine(db), [], []
    real, failures = run_pause.last_beat, [OSError("database is locked")] * 4

    def flaky(path):
        if failures:
            raise failures.pop()
        return real(path)

    async def nap(seconds):
        naps.append(seconds)
        assert run_pause.recovery_blocks_entries(db, run) is not bool(passes)
        if passes:
            raise asyncio.CancelledError

    with patch.object(run_pause, "last_beat", flaky), patch.object(engine, "claim_pass", return_value=([], [])), \
            patch.object(engine, "selection_due", return_value=[]), \
            patch("backend.automation_engine.asyncio.sleep", nap):
        assert engine.recover() is None                      # what the app lifespan calls: it must not raise
        state = pa.automation_state(db, run)["run"]["recovery"]
        assert (state["status"], state["failures"], state["error"]) == ("recovering", 1, "OSError")
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.run(on_events=passes.append))
    assert naps[:3] == [2.0, 4.0, 8.0] and passes == [[]]
    assert not run_pause.recovery_blocks_entries(db, run)
    assert pa.automation_state(db, run)["run"]["recovery"] is None
