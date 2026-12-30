"""Prompt 101: replaying signals on recorded option quotes. Causality, executable fills, coverage, ownership and routes."""
import ast
from datetime import date, timedelta
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend import auth, option_history as oh, option_history_routes, option_replay as rp, schwab
from backend.option_history import OptionHistoryError
from backend.paper import transaction
from backend.tests.option_history_fixtures import (DAY, EXPIRY, OTHER, PROFILE, chain, code, daily_bars, database_at, et, ms, quote, store)

NOW = et(20, day=date(2026, 12, 23))
STRIKES = [94, 96, 98, 100, 102, 104, 106]


def request(signals, **changes):
    body = dict(profile_id=PROFILE, name="Test", start_date=DAY, end_date=DAY, signals=signals, structure="single")
    return rp.ReplayRequest(**{**body, **changes})


def up(at=et(10), symbol="NVDA", direction="up", **changes):
    return {"kind": "submitted", "items": [{"symbol": symbol, "direction": direction, "decided_at": at.isoformat(), **changes}]}


def play(db, signals, *, benchmark=None, load_actions=None, **changes):
    return rp.run_replay(db, rp.build_spec(db, PROFILE, request(signals, **changes), now=NOW), benchmark=benchmark, load_actions=load_actions)


def session(db, spots, *, symbol="NVDA", day=DAY, start=(9, 30), edit=None, skip=()):
    """A snapshot in every slot of ``day``. ``spots`` maps a slot number to a spot; the last one stays."""
    first, spot = et(*start, 15, day=day), 100.0
    for n in range(oh.session_slots(day)):
        at = first + n * oh.SLOT
        if oh.slot_at(at) is None:
            break
        spot = spots.get(n, spot)
        rows = chain(symbol, spot, at, strikes=STRIKES)
        rows = edit(n, rows) if edit else rows
        if n not in skip:
            store(db, at, symbol, spot, rows)


@pytest.fixture
def db(tmp_path):
    return database_at(tmp_path)


def view(result, *keys):
    return {k: result[k] for k in keys or ("signals", "metrics", "positions", "trades", "rejections", "evidence", "curve")}


# ------------------------------------------------------------------------------------------- causality and fills

def test_the_contract_is_chosen_on_one_snapshot_and_filled_on_the_next(db):
    session(db, {})
    out = play(db, up(et(10)))
    pos = out["positions"][0]
    assert (pos["decided_at"], pos["selected_at"], pos["entry_at"]) == ("2026-12-16T15:00:00Z", "2026-12-16T15:00:15Z", "2026-12-16T15:05:15Z")
    leg = pos["entry_legs"][0]
    assert pos["kind"] == "CALL" and pos["entry_price"] == pytest.approx(leg["ask"] + 0.01) and leg["spread"] == pytest.approx(5 * pos["filled"], abs=0.01)
    assert leg["fees"] == pytest.approx(0.68 * pos["filled"], abs=0.01) and leg["slippage"] == pos["filled"]
    assert isinstance(pos["filled"], int) and pos["filled"] >= 1 and pos["open_quantity"] == pos["filled"]
    # Marked at the bid, so the position starts below its cost.
    assert pos["marks"][-1]["executable"] < pos["marks"][-1]["mid"] < pos["entry_price"] and out["metrics"]["net_pnl"] < 0
    assert out["coverage"]["position_mark_pct"] == 100.0


def test_changing_the_future_never_changes_the_past(tmp_path):
    base, other = (tmp_path / name for name in ("a", "b"))
    results = []
    for root, late in ((base, 100.0), (other, 80.0)):
        root.mkdir()
        db = database_at(root)
        session(db, {20: late})
        results.append(play(db, up(et(10))))
    a, b = results
    keys = ("contracts", "filled", "entry_price", "entry_at", "selected_at", "stop", "target", "entry_legs", "theoretical_entry")
    assert {k: a["positions"][0][k] for k in keys} == {k: b["positions"][0][k] for k in keys}
    cut = "2026-12-16T16:10:00Z"
    assert [p for p in a["curve"] if p["t"] < cut] == [p for p in b["curve"] if p["t"] < cut]
    assert not a["trades"] and b["trades"][0]["exit_reason"] == "stop_loss"


def test_the_decision_quote_is_not_the_fill_and_a_runaway_price_is_not_chased(db):
    session(db, {7: 110.0})         # the fill snapshot of a 10:00 decision
    out = play(db, up(et(10)))
    assert out["signals"]["rejected_by_reason"] == {"price_moved": 1} and not out["positions"] and out["metrics"]["net_pnl"] == 0


def test_a_stop_is_seen_on_one_snapshot_and_paid_on_the_next(db):
    session(db, {20: 90.0, 21: 86.0})
    out = play(db, up(et(10)))
    trade, pos = out["trades"][0], out["positions"][0]
    assert trade["exit_reason"] == "stop_loss" and trade["exit_at"] == "2026-12-16T16:15:15Z"
    assert trade["exit_price"] == pytest.approx(trade["exit_legs"][0]["bid"] - 0.01) and trade["exit_price"] < pos["stop"]
    assert out["metrics"]["net_pnl"] == pytest.approx(trade["realized_pnl"], abs=0.01) and out["metrics"]["closed_positions"] == 1


def test_a_put_answers_a_down_signal_and_an_opposite_signal_closes_it(db):
    session(db, {})
    signals = {"kind": "submitted", "items": [*up(et(10), direction="down")["items"], *up(et(11))["items"]]}
    out = play(db, signals)
    assert out["positions"][0]["kind"] == "PUT" and out["trades"][0]["exit_reason"] == "opposite_signal"
    assert out["signals"]["rejected_by_reason"] == {"closes_opposite_position": 1}


def test_entries_and_exits_take_no_more_than_the_displayed_size(db):
    def edit(n, rows):
        return [dict(q, ask_size=3, bid_size=2 if n >= 20 else 50) for q in rows]
    session(db, {}, edit=edit)
    out = play(db, up(et(10), exit_at=et(11, 15).isoformat()), starting_equity=1_000_000)
    pos = out["positions"][0]
    assert pos["requested"] > 3 and pos["filled"] == 3
    assert [(t["quantity"], t["exit_reason"]) for t in out["trades"]] == [(2, "signal_exit"), (1, "signal_exit")]
    assert out["trades"][0]["exit_at"] < out["trades"][1]["exit_at"]


def test_winners_are_trimmed_in_whole_contracts(db):
    session(db, {15: 103.0})
    out = play(db, up(et(10)), starting_equity=1_000_000)
    trims = [t for t in out["trades"] if t["is_trim"]]
    assert trims and trims[0]["exit_reason"] == "scale_out" and isinstance(trims[0]["quantity"], int)
    pos = out["positions"][0]
    assert trims[0]["quantity"] == int(pos["filled"] * 0.4) and pos["open_quantity"] + sum(t["quantity"] for t in out["trades"]) == pos["filled"]
    assert not [t for t in play(db, up(et(10)), starting_equity=1_000_000, partial_exits=False)["trades"] if t["is_trim"]]


@pytest.mark.parametrize("change, reason", [
    ({"ask_size": 0}, "ask_size_too_small"), ({"quote_time_ms": ms(et(10, 4))}, "stale_quote"), ({"volume": 5}, "volume_too_low"),
    ({"bid": 1.0}, "spread_abs_too_wide"), ({"bid": 50.0}, "crossed_quote")])
def test_the_fill_quote_must_pass_the_live_gates(db, change, reason):
    session(db, {}, edit=lambda n, rows: [dict(q, **change) for q in rows] if n == 7 else rows)
    out = play(db, up(et(10)))
    assert out["signals"]["rejected_by_reason"] == {"fill_gate_failed": 1} and reason in out["rejections"][0]["detail"]


def test_an_unaffordable_contract_is_rejected_with_its_price(db):
    session(db, {})
    out = play(db, up(et(10)), starting_equity=5_000)
    assert out["signals"]["rejected_by_reason"] == {"risk_budget": 1} and "one contract costs $" in out["rejections"][0]["detail"]
    # A defined-risk spread needs less premium, so the same account can take the same signal.
    spread = play(db, up(et(10)), starting_equity=25_000, structure="single_then_vertical")
    assert play(db, up(et(10)), starting_equity=25_000)["signals"]["filled"] == 0 and spread["positions"][0]["structure"] == "bull_call_spread"


def test_entry_confirmation_and_early_follow_through(db):
    session(db, {7: 99.9})
    assert play(db, up(et(10)), confirm_entry=True)["signals"]["rejected_by_reason"] == {"not_confirmed": 1}
    session(db, {}, day=date(2026, 12, 17))
    out = play(db, up(et(10)), end_date=date(2026, 12, 17), follow_through_sessions=1)
    assert out["trades"][0]["exit_reason"] == "no_follow_through" and out["trades"][0]["exit_at"].startswith("2026-12-17T14:35")
    assert out["metrics"]["first_session_follow_through"]["reached_quarter_r_pct"] == 0


# ------------------------------------------------------------------------------------------- verticals

def test_a_vertical_fills_both_legs_from_one_snapshot(db):
    session(db, {}, edit=lambda n, rows: [dict(q, bid_size=4) for q in rows])
    out = play(db, up(et(10), exit_at=et(12).isoformat()), structure="vertical", starting_equity=1_000_000)
    pos, (long, short) = out["positions"][0], out["positions"][0]["entry_legs"]
    assert pos["structure"] == "bull_call_spread" and pos["strikes"][0] < pos["strikes"][1]
    assert pos["entry_price"] == pytest.approx(long["ask"] - short["bid"] + 0.02) and long["quote_at"] == short["quote_at"]
    assert pos["filled"] == 4 and long["contracts"] == short["contracts"] == 4
    trade = out["trades"][0]
    assert trade["exit_price"] == pytest.approx(trade["exit_legs"][0]["bid"] - trade["exit_legs"][1]["ask"] - 0.02)
    legs = out["cost_by_leg"]
    assert all(legs[role]["contracts"] == 4 and legs[role]["fees"] > 0 for role in ("long_entry", "short_entry", "long_exit", "short_exit"))
    assert out["metrics"]["total_costs"] == pytest.approx(sum(leg[k] for leg in legs.values() for k in ("spread", "slippage", "fees")), abs=0.05)


def test_a_vertical_is_never_half_filled(tmp_path):
    def spoiled(kind):
        def edit(n, rows):
            if n != 7:
                return rows
            short = code("NVDA", "CALL", spread["strikes"][1])
            return [q for q in rows if q["symbol"] != short] if kind == "missing" else [
                dict(q, quote_time_ms=q["quote_time_ms"] + (-4_300 if q["symbol"] == short else 1_500)) for q in rows]
        return edit
    clean = tmp_path / "clean"
    clean.mkdir()
    session(database_at(clean), {})
    spread = play(database_at(clean), up(et(10)), structure="vertical")["positions"][0]
    for kind, reason in (("missing", "leg_quote_missing"), ("skewed", "legs_not_synchronized")):
        root = tmp_path / kind
        root.mkdir()
        db = database_at(root)
        session(db, {}, edit=spoiled(kind))
        out = play(db, up(et(10)), structure="vertical")
        assert out["signals"]["rejected_by_reason"] == {reason: 1} and not out["positions"] and out["metrics"]["net_pnl"] == 0
        assert out["evidence"]["coverage_complete"] is False


# ------------------------------------------------------------------------------------------- coverage

def test_a_missing_quote_is_reported_and_never_modeled(db):
    session(db, {}, skip=range(6, 78))
    out = play(db, up(et(10)))
    assert out["signals"]["rejected_by_reason"] == {"no_quotes_at_decision": 1} and not out["positions"]
    assert out["evidence"]["qualifies"] is False and any("no_quotes_at_decision" in b for b in out["evidence"]["blockers"])


def test_an_order_that_meets_no_next_snapshot_dies(tmp_path):
    for name, skip, at, reason, gap in (("gap", range(7, 78), et(10), "no_quotes_at_fill", True), ("late", (), et(15, 55), "day_order_expired", False)):
        root = tmp_path / name
        root.mkdir()
        db = database_at(root)
        session(db, {}, skip=skip)
        out = play(db, up(at))
        assert out["signals"]["rejected_by_reason"] == {reason: 1}
        assert any("no usable snapshot" in b for b in out["evidence"]["blockers"]) is gap


def test_missing_position_marks_block_qualification(db):
    session(db, {}, skip=range(30, 78))
    out = play(db, up(et(10)))
    assert out["positions"][0]["open_quantity"] and out["positions"][0]["marks"][0]["stale"] is True
    assert any("position marks are missing" in b for b in out["evidence"]["blockers"]) and any("closing position mark" in b for b in out["evidence"]["blockers"])
    assert out["coverage"]["position_mark_pct"] < 50


def test_a_position_without_quotes_at_expiry_is_written_off(db):
    session(db, {})
    spec = rp.build_spec(db, PROFILE, request(up(et(10))), now=NOW)
    spec.update(end_date=str(EXPIRY), now_ms=ms(et(20, day=EXPIRY)))
    out = rp.run_replay(db, spec)
    trade = out["trades"][-1]
    assert trade["exit_reason"] == "expired_without_quote" and trade["exit_price"] == 0 and out["positions"][0]["open_quantity"] == 0
    assert any("without an executable closing quote" in b for b in out["evidence"]["blockers"])


def test_an_after_hours_signal_waits_for_the_next_open(db):
    session(db, {}, day=date(2026, 12, 17))
    out = play(db, up(et(16)), end_date=date(2026, 12, 17))
    assert out["positions"][0]["selected_at"] == "2026-12-17T14:30:15Z"
    assert play(db, up(et(16)))["signals"]["rejected_by_reason"] == {"outside_range": 1}


def test_a_signal_waits_a_bounded_time_for_a_tradable_contract(db):
    """Right after the open, a contract's volume for the day is often still below the live gate."""
    day = date(2026, 12, 17)
    session(db, {}, day=day, edit=lambda n, rows: [dict(q, volume=5) for q in rows] if n < 3 else rows)
    out = play(db, up(et(16)), end_date=day)
    assert out["positions"][0]["selected_at"] == "2026-12-17T14:45:15Z" and out["positions"][0]["entry_at"] == "2026-12-17T14:50:15Z"
    for minutes in (0, 10):
        refused = play(db, up(et(16)), end_date=day, entry_window_minutes=minutes)
        assert refused["signals"]["rejected_by_reason"] == {"no_contract_passed": 1} and "volume_too_low" in refused["rejections"][0]["detail"]
    newer = {"kind": "submitted", "items": [*up(et(16))["items"], *up(et(9, 41, day=day), direction="down")["items"]]}
    out = play(db, newer, end_date=day)
    assert out["signals"]["rejected_by_reason"] == {"superseded": 1} and out["positions"][0]["kind"] == "PUT"
    # Money is not a market condition: an order that does not fit the account is refused at once.
    assert play(db, up(et(11, day=day)), end_date=day, starting_equity=5_000)["rejections"][0]["at"] == "2026-12-17T16:00:15Z"


# ------------------------------------------------------------------------------------------- benchmark and theory

class Benchmark:
    """The interface of backend.benchmark, which another Prompt 101 worker owns."""

    class SpyLedger:
        def __init__(self, cash, first_open):
            self.shares = cash / first_open

        def mark(self, day, close, *, dividend=0., split=1., final=True):
            assert final and split == 1
            self.shares *= 1 + dividend / close
            return self.shares * close, self.shares * close

    @staticmethod
    def report(rows, starting_equity, *, coverage_errors=(), forward=False):
        assert forward is False and all(r["spy_equity"] for r in rows)
        return {"status": "insufficient_data" if coverage_errors else "meets_targets", "blockers": list(coverage_errors)}


def actions(_db, symbols, start, end):
    assert symbols == ["SPY"] and start <= end
    return {"events": {"2026-12-16": {"SPY": {"cash": 6.0, "pay_date": None, "split": 1}}}, "errors": []}


LAB = {"kind": "lab_run", "run_id": "run1"}         # a repeatable rule: the only kind of source here that can qualify


def screen(db, signals=LAB, **changes):
    """A replay with everything else a qualifying result needs."""
    return play(db, signals, **{"benchmark": Benchmark, "load_actions": actions, **changes})["evidence"]


def test_spy_needs_real_bars_and_known_distributions(db):
    session(db, {})
    lab(db)
    daily_bars(db, "SPY", [600.0] * 30)
    out = play(db, LAB, benchmark=Benchmark, load_actions=actions)
    assert out["evidence"]["coverage_complete"] and out["evidence"]["qualifies"] and out["trades"]
    assert (out["evidence"]["automatic_promotion"], out["evidence"]["promotion_ready"], out["evidence"]["scope"]) == (False, False, "research_screen")
    assert out["daily"][0]["spy_equity"] == pytest.approx(101_000)
    unknown = screen(db, load_actions=lambda *a: {"events": {}, "errors": ["SPY 2026-12-18: no source."]})
    assert unknown["qualifies"] is False and unknown["blockers"] == ["SPY 2026-12-18: no source."]

    def broken(*_args):
        raise RuntimeError("no table")
    assert screen(db, load_actions=broken)["blockers"] == ["SPY distributions are unavailable."]


def test_a_profiles_own_distributions_are_asked_for(db):
    session(db, {})
    lab(db)
    daily_bars(db, "SPY", [600.0] * 30)
    asked = []

    def load_actions(db_path, symbols, start, end, profile_id=None, interval="1d"):
        asked.append((symbols, start, end, profile_id, interval))
        return {"events": {}, "errors": []}
    with patch.object(rp, "_sibling", lambda name: SimpleNamespace(load_actions=load_actions) if name == "corporate_actions" else Benchmark):
        assert play(db, LAB)["evidence"]["qualifies"]
    assert asked == [(["SPY"], str(DAY), str(DAY), PROFILE, "1d")]


# ------------------------------------------------------------------------------------------- what can be evidence

def test_hand_picked_signals_and_empty_results_never_qualify(db):
    session(db, {})
    lab(db)
    lab(db, run="run2", reason="window_end")            # its position is never closed
    daily_bars(db, "SPY", [600.0] * 30)
    chosen = play(db, up(et(10), exit_at=et(12).isoformat()), benchmark=Benchmark, load_actions=actions)
    assert chosen["trades"] and chosen["evidence"]["coverage_complete"] and not chosen["evidence"]["qualifies"]
    assert "chosen by hand" in chosen["evidence"]["disqualifiers"][0] and chosen["benchmark"]["status"] == "insufficient_data"
    for source, changes in ((LAB, {"starting_equity": 1_000}), ({**LAB, "run_id": "run2"}, {})):
        empty = screen(db, source, **changes)
        assert empty["coverage_complete"] and not empty["qualifies"] and "opened and closed" in empty["disqualifiers"][0]


def test_every_requested_ticker_needs_all_its_snapshots(db):
    session(db, {}, skip=[60])                          # long after the position was closed
    lab(db)
    daily_bars(db, "SPY", [600.0] * 30)
    assert screen(db)["blockers"] == ["NVDA: 1 of 78 snapshots are missing, first on 2026-12-16."]
    with transaction(db) as connection:                 # a ticker of the run that gave no signal
        connection.execute("""UPDATE sim_runs SET symbols_json='["NVDA", "AMD"]'""")
    evidence = screen(db)
    assert "AMD: 78 of 78 snapshots are missing, first on 2026-12-16." in evidence["blockers"] and not evidence["qualifies"]


def test_a_cached_strategy_needs_the_candles_of_every_ticker(db):
    session(db, {})
    days = daily_bars(db, "NVDA", [100.0 + n % 3 for n in range(60)])
    daily_bars(db, "AMD", [100.0] * 10)
    daily_bars(db, "SPY", [600.0] * 60)
    source = {"kind": "cached", "symbols": ["NVDA", "AMD", "META"], "strategy": "ema", "interval": "1d"}
    blockers = screen(db, source)["blockers"]
    assert "META: no cached 1d candles." in blockers and "AMD: too few earlier 1d candles for ema." in blockers
    assert not any(text.startswith("NVDA") for text in blockers)
    with pytest.raises(OptionHistoryError, match="No cached candles"):          # SPY is loaded with every request and must not hide this
        play(db, {**source, "symbols": ["META"]})
    with transaction(db) as connection:
        connection.execute("DELETE FROM history_bars WHERE symbol='NVDA' AND ts_ms>?", (ms(et(0, day=days[-2])),))
    assert "NVDA: 1 of 1 1d candles are missing, first on 2026-12-16." in screen(db, source)["blockers"]


@pytest.mark.parametrize("change, data", [({"quote_time_ms": ms(et(10, 4))}, True), ({"bid": 50.0}, True), ({"volume": 5}, False), ({"ask_size": 0}, False)])
def test_a_fill_refused_for_bad_data_is_a_gap_and_one_refused_by_the_market_is_not(db, change, data):
    session(db, {}, edit=lambda n, rows: [dict(q, **change) for q in rows] if n == 7 else rows)
    out = play(db, up(et(10)))
    assert out["signals"]["rejected_by_reason"] == {"fill_gate_failed": 1}
    assert any("fill_gate_failed" in text for text in out["evidence"]["blockers"]) is data


@pytest.mark.parametrize("structure", ["single", "vertical"])
def test_a_selection_that_only_stale_quotes_prevented_is_a_gap(tmp_path, structure):
    for name, change, data in (("stale", {"quote_time_ms": ms(et(9, 30))}, True), ("thin", {"volume": 5}, False)):
        root = tmp_path / name
        root.mkdir()
        db = database_at(root)
        session(db, {}, edit=lambda n, rows, change=change: [dict(q, **change) for q in rows] if n < 20 else rows)
        out = play(db, up(et(10)), structure=structure, entry_window_minutes=0)
        assert out["signals"]["filled"] == 0 and any(f"no_{'contract' if structure == 'single' else 'vertical'}_passed" in b for b in out["evidence"]["blockers"]) is data


def test_an_unknown_direction_is_a_gap(db):
    session(db, {})
    lab(db, instrument="option", config={"strategy": "ema"})
    assert any("direction_not_recoverable" in text for text in play(db, LAB)["evidence"]["blockers"])


# ------------------------------------------------------------------------------------------- deadlines

def test_a_window_whose_snapshots_are_missing_is_reported_and_not_extended(db):
    def edit(n, rows):
        return [dict(q, volume=5) for q in rows] if n <= 6 else rows
    session(db, {}, edit=edit, skip=range(7, 20))       # tradable again at 11:10, long after the 30 minutes
    out = play(db, up(et(10)))
    assert out["signals"]["rejected_by_reason"] == {"entry_window_missed": 1} and not out["positions"]
    assert any("entry_window_missed" in text for text in out["evidence"]["blockers"])


def test_a_window_cut_off_by_missing_snapshots_until_the_close_is_reported(db):
    session(db, {}, edit=lambda n, rows: [dict(q, volume=5) for q in rows], skip=range(7, 78))
    assert play(db, up(et(10)))["signals"]["rejected_by_reason"] == {"entry_window_missed": 1}


def test_nothing_is_bought_for_a_signal_that_is_already_over(db):
    session(db, {}, edit=lambda n, rows: [dict(q, volume=5) for q in rows] if n < 9 else rows)
    for decided, over in ((et(10, 16), et(10, 17)), (et(10, 16), et(10, 22)), (et(10), et(10, 14))):     # before the decision, before the fill, while waiting
        out = play(db, up(decided, exit_at=over.isoformat()))
        assert out["signals"]["rejected_by_reason"] == {"signal_ended": 1} and not out["positions"], (decided, over)
    assert play(db, up(et(10, 16), exit_at=et(10, 17).isoformat()), follow_signal_exit=False)["positions"]


# ------------------------------------------------------------------------------------------- closing side

def held(db, edit, **changes):
    session(db, {}, edit=lambda n, rows: edit(rows) if n >= 40 else rows)
    return play(db, up(et(10)), **changes)


@pytest.mark.parametrize("change", [{"bid_size": 0}, {"quote_time_ms": ms(et(12, 45))}])
def test_a_bid_without_size_or_in_step_with_another_spot_is_no_mark(db, change):
    out = held(db, lambda rows: [dict(q, **change) for q in rows])
    assert out["positions"][0]["marks"][-1]["stale"] and any("closing position mark" in text for text in out["evidence"]["blockers"])


def test_contracts_beyond_the_displayed_size_at_the_end_are_reported(db):
    out = held(db, lambda rows: [dict(q, bid_size=1) for q in rows])
    quantity = out["positions"][0]["open_quantity"]
    assert quantity > 1 and out["positions"][0]["marks"][-1]["residual"] == out["coverage"]["residual_contracts"] == quantity - 1
    assert any(f"{quantity - 1} of {quantity} open contracts had no displayed buyer" in text for text in out["evidence"]["blockers"])


def test_a_vertical_worth_more_than_its_width_is_refused(db):
    def edit(rows):
        lowest = min(q["strike"] for q in rows)
        return [dict(q, bid=60.0, ask=60.1) if q["kind"] == "CALL" and q["strike"] <= lowest + 6 else q for q in rows]
    out = held(db, edit, structure="vertical")
    assert out["positions"][0]["strikes"][0] <= 100 and not out["trades"]
    assert any("more than its width" in text for text in out["evidence"]["blockers"]) and out["positions"][0]["marks"][-1]["stale"]


@pytest.mark.parametrize("spot, reason", [(80.0, "expired_worthless"), (120.0, "expired_without_quote")])
def test_a_missing_bid_proves_nothing_unless_the_stock_is_past_the_strike(db, spot, reason):
    session(db, {})
    first = et(9, 30, 15, day=EXPIRY)
    for n in range(78):
        at = first + n * oh.SLOT
        rows = [dict(quote("NVDA", "CALL", strike, spot, at), bid=0.0, ask=0.05, bid_size=0) for strike in STRIKES]
        store(db, at, "NVDA", spot, rows)
    spec = rp.build_spec(db, PROFILE, request(up(et(10))), now=NOW)
    spec.update(end_date=str(EXPIRY), now_ms=ms(et(20, day=EXPIRY)))
    out = rp.run_replay(db, spec)
    assert out["trades"][-1]["exit_reason"] == reason and out["coverage"]["blocked_exit_attempts"]
    assert any("without an executable closing quote" in text for text in out["evidence"]["blockers"]) is (reason == "expired_without_quote")


# ------------------------------------------------------------------------------------------- a dataset that changes underneath

def imported(db, owner=PROFILE, name="oh_" + "1" * 32):
    with transaction(db) as connection:
        connection.execute("INSERT OR IGNORE INTO workstation_profiles VALUES (?, 'Other', '👤', '')", (owner,))
        connection.execute("INSERT INTO option_history_datasets VALUES (?, ?, 'import', 'n', 'v', 'ref', 0, '')", (name, owner))
        connection.execute("UPDATE option_history_snapshots SET dataset_id=? WHERE dataset_id='schwab'", (name,))
        connection.execute("UPDATE option_history_datasets SET quote_rows=(SELECT SUM(quotes) FROM option_history_snapshots) WHERE id=?", (name,))
    return name


def test_a_deleted_snapshots_id_never_leads_to_another_profiles_quotes(db):
    session(db, {})
    mine = imported(db)
    done, step = [], rp._Replay.step

    def swap(self, snap, queue):
        if not done and snap["captured_ms"] >= ms(et(10)):
            assert oh.delete_dataset(db, mine, PROFILE)
            session(db, {}, edit=lambda n, rows: [dict(q, bid=9.0, ask=9.1) for q in rows])
            imported(db, OTHER, "oh_" + "2" * 32)
            with oh.reader(db) as connection:
                done.append(connection.execute("SELECT dataset_id FROM option_history_snapshots WHERE id=?", (snap["id"],)).fetchone()[0])
        step(self, snap, queue)
    with patch.object(rp._Replay, "step", swap), pytest.raises(OptionHistoryError, match="changed while") as error:
        play(db, up(et(10)), dataset_id=mine)
    assert done == ["oh_" + "2" * 32] and error.value.status == 409         # the id was reused, by the other profile


def test_quotes_added_or_removed_during_a_replay_stop_it(db):
    session(db, {}, skip=[70])
    step, done = rp._Replay.step, []

    def add(self, snap, queue):
        step(self, snap, queue)
        if not done:
            done.append(1)
            at = et(9, 30, 15) + 70 * oh.SLOT
            store(db, at, "NVDA", 100.0, chain("NVDA", 100.0, at, strikes=STRIKES))
    with patch.object(rp._Replay, "step", add), pytest.raises(OptionHistoryError, match="changed while"):
        play(db, up(et(10)))


def test_theory_is_shown_beside_the_quotes_and_never_qualifies(db):
    session(db, {})
    daily_bars(db, "NVDA", [100 + (n % 2) for n in range(60)])
    out = play(db, up(et(10), exit_at=et(12).isoformat()))
    trade, pos = out["trades"][0], out["positions"][0]
    assert pos["volatility_basis"] == "realized" and trade["theoretical"]["entry_price"] != trade["entry_price"]
    compared = out["comparison"]
    assert compared["theoretical_qualifies"] is False and compared["actual_net_pnl"] == trade["realized_pnl"]
    assert compared["model_overstatement"] == pytest.approx(compared["theoretical_net_pnl"] - compared["actual_net_pnl"], abs=0.02)
    assert out["evidence"]["kind"] == "executable_quotes" and out["evidence"]["modeled"] is False


def test_volatility_uses_only_closes_before_the_entry_day(tmp_path):
    seen = []
    for name, last in (("a", 100.0), ("b", 300.0)):
        root = tmp_path / name
        root.mkdir()
        db = database_at(root)
        session(db, {})
        daily_bars(db, "NVDA", [100 + (n % 2) for n in range(59)] + [last])       # the last close is the entry day's
        seen.append(play(db, up(et(10)))["positions"][0]["volatility"])
    assert seen[0] == seen[1]


# ------------------------------------------------------------------------------------------- signal sources

def test_cached_signals_come_from_closed_candles_and_ignore_later_ones(tmp_path):
    closes = [100 - 0.2 * n for n in range(60)] + [100, 104, 108, 112, 116]
    results = []
    for name, tail in (("a", 1.0), ("b", 0.3)):
        root = tmp_path / name
        root.mkdir()
        db = database_at(root)
        days = daily_bars(db, "NVDA", [*closes[:-2], *(c * tail for c in closes[-2:])], last=date(2026, 12, 23))
        source = {"kind": "cached", "symbols": ["NVDA"], "strategy": "ema", "interval": "1d"}
        spec = rp.build_spec(db, PROFILE, request(source, start_date=days[-6], end_date=days[-1]), now=NOW)
        results.append((days, rp._resolve_signals(db, spec, days[-6], days[-1], lambda: None)))
    (days, a), (_, b) = results
    cutoff = ms(et(16, day=days[-3]))
    early = [s for s in a if s["decided_ms"] <= cutoff]
    assert early and early == [s for s in b if s["decided_ms"] <= cutoff] and early[0]["direction"] == 1
    assert all(s["decided_ms"] == ms(et(16, day=d)) for s in a for d in days if ms(et(9, day=d)) < s["decided_ms"] < ms(et(17, day=d)))


def test_an_unknown_or_ai_strategy_is_refused(db):
    for name in ("nothing", "ai"):
        with pytest.raises(OptionHistoryError):
            rp.build_spec(db, PROFILE, request({"kind": "cached", "symbols": ["SPY"], "strategy": name}), now=NOW)


def lab(db, *, run="run1", profile=PROFILE, instrument="stock", config=None, reason="stop_loss"):
    with transaction(db) as connection:
        connection.execute("INSERT OR IGNORE INTO workstation_profiles VALUES (?, 'Other', '👤', '')", (profile,))
        connection.execute("""INSERT INTO sim_experiments (id, profile_id, name, mode, granularity, interval, config_json, status, created_at)
                              VALUES (?, ?, 'Lab', ?, 'multi_day', '15m', ?, 'completed', '2026-12-17')""",
                           ("sim_" + run, profile, "single_strategy" if instrument == "stock" else "options_sim", json.dumps({"config": config or {}})))
        connection.execute("""INSERT INTO sim_runs (id, experiment_id, variant, start_date, end_date, symbols_json, starting_equity, ending_equity, net_pnl,
                              return_pct, total_trades, metrics_json, curve_json) VALUES (?, ?, 'baseline', '2026-12-16', '2026-12-16', '["NVDA"]', 1, 1, 0, 0, 1, '{}', '[]')""",
                           (run, "sim_" + run))
        connection.execute("""INSERT INTO sim_trades (run_id, symbol, instrument, side, entry_time, exit_time, entry_price, exit_price, quantity, realized_pnl, exit_reason)
                              VALUES (?, 'NVDA', ?, 'long', '2026-12-16T15:00:00Z', '2026-12-16T17:00:00Z', 1, 2, 1, 99999, ?)""", (run, instrument, reason))


def test_a_lab_run_gives_times_and_directions_only(db):
    session(db, {})
    lab(db)
    out = play(db, {"kind": "lab_run", "run_id": "run1"})
    assert out["signals"]["source"] == "lab_run" and out["positions"][0]["decided_at"] == "2026-12-16T15:00:00Z"
    assert out["trades"][0]["exit_reason"] == "signal_exit" and out["trades"][0]["exit_at"] == "2026-12-16T17:05:15Z"
    assert "run1" not in json.dumps(out) and "99999" not in json.dumps(out)
    lab(db, run="run2", reason="window_end")
    assert not play(db, {"kind": "lab_run", "run_id": "run2"})["trades"]
    assert not play(db, {"kind": "lab_run", "run_id": "run1"}, follow_signal_exit=False)["trades"]
    assert {r["id"] for r in rp.lab_runs(db, PROFILE)} == {"run1", "run2"}


def test_a_modeled_option_run_never_passes_on_its_modeled_exit(db):
    lab(db, instrument="option", config={"strategy": "ema"})
    spec = rp.build_spec(db, PROFILE, request({"kind": "lab_run", "run_id": "run1"}), now=NOW)
    assert spec["signals"]["strategy"] == "ema" and spec["signals"]["items"][0]["exit_ms"] is None and spec["signals"]["items"][0]["direction"] == 0
    session(db, {})
    assert rp.run_replay(db, spec)["signals"]["rejected_by_reason"] == {"direction_not_recoverable": 1}      # no candles, so no guess


def test_someone_elses_lab_run_looks_like_no_lab_run(db):
    lab(db, profile=OTHER)
    messages = set()
    for run in ("run1", "missing"):
        with pytest.raises(OptionHistoryError) as error:
            rp.build_spec(db, PROFILE, request({"kind": "lab_run", "run_id": run}), now=NOW)
        messages.add((error.value.status, str(error.value)))
    assert messages == {(404, "Lab run not found.")} and not rp.lab_runs(db, PROFILE)


@pytest.mark.parametrize("change", [
    {"commission_per_contract": 0}, {"slippage_per_share": 0}, {"slippage_per_share": -1}, {"risk_pct": 0.5}, {"max_position_pct": 1}, {"mode": "live"},
    {"allow_modeled": True}, {"starting_equity": float("nan")}, {"end_date": "2099-01-01"}, {"start_date": "2026-12-17"}, {"structure": "naked_put"},
    {"signals": up(et(10), exit_at=et(9).isoformat())}, {"signals": {"kind": "submitted", "items": []}}, {"signals": up(symbol="../x")},
    {"signals": {"kind": "submitted", "items": [{"symbol": "SPY", "direction": "up", "decided_at": "2026-12-16T10:00:00"}]}}])
def test_a_request_cannot_loosen_the_rules(change):
    with pytest.raises(ValidationError):
        request(**{"signals": up(), **change})


def test_a_signal_from_the_future_is_refused(db):
    with pytest.raises(OptionHistoryError, match="future"):
        rp.build_spec(db, PROFILE, request(up(NOW + timedelta(days=1))), now=NOW)


# ------------------------------------------------------------------------------------------- jobs and routes

def test_the_modules_reach_no_order_or_account_code():
    root, banned = Path(oh.__file__).parent, {"venues", "live_execution", "live_automation", "live_accounts", "paper_automation", "automation_engine", "webull",
                                              "brokers", "ai_router", "news"}
    for name in ("option_history", "option_replay", "option_history_routes"):
        text = (root / f"{name}.py").read_text()
        used = {a.name for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.Import, ast.ImportFrom)) for a in node.names}
        assert not used & banned and "/trader/" not in text and "json_body" not in text
    assert "schwab" not in {a.name for node in ast.walk(ast.parse((root / "option_replay.py").read_text())) if isinstance(node, ast.ImportFrom) for a in node.names}


@pytest.fixture
def web(db):
    app = FastAPI()
    app.include_router(option_history_routes.router)
    app.state.feed = SimpleNamespace(db_path=db)
    # Only the local login state may be read. Any other use of the provider raises.
    with patch.object(schwab, "get_client", return_value=SimpleNamespace(state=lambda: "needs_login")), TestClient(app) as client:
        yield client


def body(**changes):
    return dict(profile_id=PROFILE, name="Web", start_date=str(DAY), end_date=str(DAY), signals=up(), structure="single", **changes)


def test_routes_run_a_replay_in_its_own_process(db, web):
    session(db, {})
    made = web.post("/api/option-history/replays", json=body())
    assert made.status_code == 202 and made.json()["status"] == "running" and made.headers["cache-control"] == "no-store"
    address = f"/api/option-history/replays/{made.json()['id']}?profile_id={PROFILE}"
    for _ in range(200):
        found = web.get(address).json()
        if found["status"] != "running":
            break
        time.sleep(0.1)
    assert found["status"] == "completed", found["error"]
    assert found["result"]["positions"] and found["request"]["signals"] == {"kind": "submitted", "count": 1}
    listed = web.get(f"/api/option-history/replays?profile_id={PROFILE}").json()["replays"]
    assert listed[0]["summary"]["signals"]["filled"] == 1 and "result" not in listed[0]
    assert web.delete(address).json() == {"deleted": True} and web.get(address).status_code == 404


def test_a_replay_left_by_a_restart_is_shown_as_interrupted(db):
    session(db, {})
    done = rp.start_replay(db, request(up()), synchronous=True, now=NOW)
    assert done["status"] == "completed"
    with transaction(db) as connection:
        connection.execute("UPDATE option_history_replays SET status='running', result_json=NULL")
    assert rp.get_replay(db, done["id"], PROFILE)["status"] == "interrupted"
    failed = rp.start_replay(db, request(up(), start_date=date(2026, 12, 19), end_date=date(2026, 12, 19)), synchronous=True, now=NOW)
    assert failed["status"] == "failed" and "no completed trading session" in failed["error"]


ROUTES = [("GET", f"/{path}?profile_id={PROFILE}") for path in ("status", "coverage", "datasets", "lab-runs", "replays", "replays/or_none")] + [
    ("DELETE", f"/replays/or_none?profile_id={PROFILE}"), ("DELETE", f"/datasets/oh_none?profile_id={PROFILE}"), ("POST", "/replays"), ("POST", "/imports")]


@pytest.mark.parametrize("method, path", ROUTES)
def test_every_route_is_paper_local_and_owned(db, web, method, path):
    content = body() if path == "/replays" else dict(profile_id=PROFILE, name="n", vendor="v", license_ref="ref", license_confirmed=True, data="x")
    options = {"json": content} if method == "POST" else {}
    address = "/api/option-history" + path
    assert web.request(method, address, headers={"X-Bullward-Environment": "live"}, **options).status_code == 403
    assert web.request(method, address, headers={"Origin": "https://evil.example"}, **options).status_code == 403
    auth.create_account(db, auth.SignUp(display_name="Owner", login="owner", password="Correct-Horse-1", profile_id=PROFILE))
    assert web.request(method, address, **options).status_code == 401
    with transaction(db) as connection:
        connection.execute("INSERT INTO workstation_profiles VALUES (?, 'Other', '👤', '')", (OTHER,))
    stranger = auth.create_account(db, auth.SignUp(display_name="Other", login="other", password="Correct-Horse-1", profile_id=OTHER))
    web.cookies.set(auth.COOKIE_NAME, auth.create_session(db, stranger["id"])[0])
    assert web.request(method, address, **options).status_code == 403
    web.cookies.set(auth.COOKIE_NAME, auth.create_session(db, PROFILE)[0])
    expected = 404 if "none" in path else {"/replays": 202, "/imports": 422}[path] if method == "POST" else 200
    assert web.request(method, address, **options).status_code == expected


def test_someone_elses_replay_looks_like_no_replay(db, web):
    session(db, {})
    done = rp.start_replay(db, request(up()), synchronous=True, now=NOW)
    with transaction(db) as connection:
        connection.execute("INSERT INTO workstation_profiles VALUES (?, 'Other', '👤', '')", (OTHER,))
    for method in ("GET", "DELETE"):
        a = web.request(method, f"/api/option-history/replays/{done['id']}?profile_id={OTHER}")
        b = web.request(method, f"/api/option-history/replays/or_missing?profile_id={OTHER}")
        assert (a.status_code, a.json()) == (b.status_code, b.json()) == (404, {"detail": "Replay not found."})
    assert web.get(f"/api/option-history/replays?profile_id={OTHER}").json() == {"replays": []}
    unknown = web.get("/api/option-history/replays?profile_id=00000000-0000-4000-8000-0000000000ff")
    assert unknown.status_code == 404


def test_an_import_error_names_the_rows(web):
    text = ",".join(oh.REQUIRED) + "\n" + ",".join(["x"] * len(oh.REQUIRED))
    answer = web.post("/api/option-history/imports", json=dict(profile_id=PROFILE, name="n", vendor="v", license_ref="ref", license_confirmed=True, data=text))
    assert answer.status_code == 422 and answer.json()["detail"]["rows"][0]["row"] == 2
    answer = web.post("/api/option-history/imports", json=dict(profile_id=PROFILE, name="n", vendor="v", license_ref="ref", license_confirmed=False, data=text))
    assert answer.status_code == 422
