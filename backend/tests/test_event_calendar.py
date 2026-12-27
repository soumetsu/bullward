"""FOMC and earnings blackout: trading-day arithmetic, coverage and the earnings file. No network."""
from datetime import UTC, date, datetime
import json

import pytest

from backend import event_calendar as ec

KEYS = {"blocked", "status", "reason", "event_kind", "event_date", "trading_days_away"}
FAR = {"AAPL": ["2026-10-29", "2027-01-28"]}


@pytest.fixture(autouse=True)
def no_configured_file(monkeypatch):
    monkeypatch.delenv(ec.EARNINGS_ENV, raising=False)


def at(day, hour=21):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00")


def status(day, symbol="AAPL", earnings=FAR, **kwargs):
    result = ec.blackout_status(symbol, at(day), earnings_dates=earnings, **kwargs)
    assert set(result) == KEYS and result["status"] in ec.STATUSES
    assert result["blocked"] is result["status"].startswith("blocked_")
    return result


def test_fomc_window_counts_trading_days_not_calendar_days():
    # The decision of Wednesday, December 9, 2026: Monday is two trading days before it, Friday three.
    assert [(status(day)["status"], status(day)["trading_days_away"]) for day in
            ("2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10")] == [
        ("verified_clear", None), ("blocked_fomc", 2), ("blocked_fomc", 1), ("blocked_fomc", 0), ("verified_clear", None)]
    blocked = status("2026-12-07")
    assert (blocked["event_kind"], blocked["event_date"]) == ("fomc", "2026-12-09")
    assert status("2026-12-05")["trading_days_away"] == 2          # Saturday counts as Monday's session


def test_earnings_window_skips_weekends_and_holidays():
    # Monday, December 28, 2026: Christmas and the weekend lie between, so December 23 is two trading days before it.
    earnings = {"aapl": ["2026-12-28"]}
    assert [status(day, earnings=earnings)["trading_days_away"] for day in ("2026-12-22", "2026-12-23", "2026-12-24")] == [
        None, 2, 1]
    blocked = status("2026-12-24", earnings=earnings)
    assert (blocked["status"], blocked["event_kind"], blocked["event_date"]) == ("blocked_earnings", "earnings", "2026-12-28")
    assert status("2026-12-23", earnings=earnings, window_trading_days=1)["status"] == "verified_clear"


def test_the_eastern_date_decides_near_midnight_utc():
    # 02:00 UTC on December 7 is still Sunday evening in New York; 02:00 UTC on December 10 is still the decision day.
    late = ec.blackout_status("AAPL", at("2026-12-10", 2), earnings_dates=FAR)
    assert (late["status"], late["trading_days_away"]) == ("blocked_fomc", 0)


@pytest.mark.parametrize("earnings", [{}, {"MSFT": ["2027-01-28"]}, {"AAPL": []}, {"AAPL": ["2026-10-29"]},
                                      {"AAPL": ["2027-10-28"]}])
def test_missing_past_only_or_gappy_schedules_are_never_reported_clear(earnings):
    result = status("2026-12-21", earnings=earnings)
    assert (result["status"], result["blocked"]) == ("calendar_unavailable", False)
    assert "AAPL" in result["reason"]
    assert ec.blackout_status("AAPL", at("2026-12-21"))["status"] == "calendar_unavailable"


def test_declared_coverage_must_contain_the_whole_window():
    entry = {"AAPL": {"dates": [], "covered_from": "2026-12-01", "covered_through": "2026-12-18"}}
    assert [status(day, earnings=entry)["status"] for day in ("2026-12-16", "2026-12-17", "2026-11-30")] == [
        "verified_clear", "calendar_unavailable", "calendar_unavailable"]


def test_fomc_blocks_even_without_an_earnings_schedule():
    assert status("2026-12-08", earnings={})["status"] == "blocked_fomc"


def test_funds_have_no_blackout_and_the_flag_overrides_the_list():
    for symbol in ("SPY", "XLK", "SGOV"):
        assert status("2026-12-09", symbol, earnings=None)["status"] == "verified_clear"
    assert status("2026-12-09", "ZZZZ", is_etf=True)["status"] == "verified_clear"
    assert status("2026-12-09", "SPY", is_etf=False)["status"] == "blocked_fomc"


def test_dates_outside_the_known_schedule_are_unavailable():
    assert status("2019-12-20", earnings={"AAPL": ["2020-01-28"]})["status"] == "calendar_unavailable"
    assert status("2028-02-01", earnings={"AAPL": ["2028-04-28"]})["status"] == "calendar_unavailable"
    assert status("2010-01-05")["status"] == "calendar_unavailable"


def test_fomc_dates_are_sessions_and_follow_the_official_calendar():
    assert list(ec.FOMC_DATES) == sorted(set(ec.FOMC_DATES))
    assert not set(ec.FOMC_DATES) - set(ec._sessions())
    counts = {year: sum(day.year == year for day in ec.FOMC_DATES) for year in range(2020, 2028)}
    assert counts == {2020: 7, **{year: 8 for year in range(2021, 2027)}, 2027: 7}
    # Cancelled in March 2020; a strategy meeting without an announcement in October 2027; December 2027 was dropped.
    assert not {date(2020, 3, 18), date(2027, 10, 27), date(2027, 12, 8)} & set(ec.FOMC_DATES)
    assert date(2027, 11, 17) in ec.FOMC_DATES


def test_saved_schedule_is_read_beside_the_database_or_from_the_setting(tmp_path, monkeypatch):
    db = tmp_path / "market.sqlite3"
    path = ec.store_path(db)
    ec.save_earnings(path, "aapl", ["2027-01-28", "2026-12-23"], covered_from="2026-12-01", covered_through="2027-02-28")
    ec.save_earnings(path, "MSFT", ["2027-01-27"])
    assert set(json.loads(path.read_text())) == {"AAPL", "MSFT"}
    assert ec.blackout_status("AAPL", at("2026-12-21"), db_path=db)["status"] == "blocked_earnings"
    assert ec.blackout_status("AAPL", at("2026-12-28"), db_path=db)["status"] == "verified_clear"
    assert ec.blackout_status("NVDA", at("2026-12-28"), db_path=db)["status"] == "calendar_unavailable"
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"NVDA": ["2026-12-29"]}))
    monkeypatch.setenv(ec.EARNINGS_ENV, str(other))
    assert ec.blackout_status("NVDA", at("2026-12-28"), db_path=db)["status"] == "blocked_earnings"


def test_a_broken_file_leaves_symbols_unverified_and_is_not_overwritten(tmp_path, caplog):
    db = tmp_path / "market.sqlite3"
    path = ec.store_path(db)
    path.write_text("{broken")
    assert ec.blackout_status("AAPL", at("2026-12-21"), db_path=db)["status"] == "calendar_unavailable"
    assert "unreadable" in caplog.text
    with pytest.raises(ValueError):
        ec.save_earnings(path, "AAPL", ["2027-01-28"])
    assert path.read_text() == "{broken"


@pytest.mark.parametrize("call", [
    lambda: ec.blackout_status("AAPL", datetime(2026, 12, 21, 21)),
    lambda: ec.blackout_status("AAPL", datetime(2026, 12, 21, 21, tzinfo=UTC), window_trading_days=-1),
    lambda: ec.blackout_status(" ", datetime(2026, 12, 21, 21, tzinfo=UTC)),
    lambda: ec.blackout_status("AAPL", datetime(2026, 12, 21, 21, tzinfo=UTC), earnings_dates={"AAPL": ["soon"]}),
])
def test_invalid_input_raises(call):
    with pytest.raises(ValueError):
        call()
