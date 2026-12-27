"""Tests for the curated automation universe, priority/focus ordering, and ranking integration."""

from datetime import UTC, datetime
import pytest

from backend import ticker_ranking, universe


def test_curated_defaults_cover_all_sleeves_without_priority_or_overlap_collisions():
    resolved = universe.resolve_universe({"preset": "curated"})
    assert resolved["preset"] == "curated"
    assert len(resolved["symbols"]) == 37
    assert tuple(resolved["symbols"]) == universe.MULTI_SLEEVE_SYMBOLS
    assert universe.resolve_universe({"preset": "multi_sleeve"})["symbols"] == resolved["symbols"]
    assert resolved["symbols"][:3] == ["SPY", "QQQ", "IWM"]
    assert universe.prioritize_symbols(["SPY", "GLD", "NEM"]) == ["SPY", "GLD", "NEM"]
    pm = ["SLV", "GDX", "NEM", "WPM", "AEM"]
    for sym in pm:
        assert resolved["focus"][sym] == "normal"
        assert resolved["categories"][sym] == "precious_metals"
    for sym in ("SPY", "QQQ", "AAPL", "NVDA", "TSLA"):
        assert sym in resolved["symbols"]
        assert resolved["focus"][sym] == "normal"

    # Zero canonical overlap-group collisions inside the curated default list.
    seen_groups = {}
    for sym in resolved["symbols"]:
        gkey, _ = ticker_ranking.overlap_group(sym)
        if gkey:
            assert gkey not in seen_groups, f"{sym} collides with {seen_groups[gkey]} in group {gkey}"
            seen_groups[gkey] = sym


def test_presets_exclude_include_focus_and_validation():
    spy_qqq = universe.resolve_universe({"preset": "spy_qqq"})
    assert spy_qqq["symbols"] == ["SPY", "QQQ"]

    custom = universe.resolve_universe({
        "preset": "curated",
        "excluded": ["TSLA", "PLTR"],
        "included": ["FCX", "COIN"],
        "focus": {"FCX": "high", "GLD": "low"},
    })
    assert "TSLA" not in custom["symbols"]
    assert "PLTR" not in custom["symbols"]
    assert "FCX" in custom["symbols"]
    assert "COIN" in custom["symbols"]
    assert custom["focus"]["FCX"] == "high"
    assert custom["focus"]["GLD"] == "low"
    # High-focus symbols appear before normal and low-focus symbols.
    assert custom["symbols"].index("FCX") < custom["symbols"].index("SPY")
    assert custom["symbols"].index("SPY") < custom["symbols"].index("GLD")

    with pytest.raises(ValueError):
        universe.resolve_universe({"preset": "spy_qqq", "excluded": ["SPY", "QQQ"]})
    assert len(universe.resolve_universe({"preset": "curated", "included": [f"T{i}" for i in range(8)]})["symbols"]) == 45
    with pytest.raises(ValueError):
        universe.resolve_universe({"preset": "custom", "included": [f"T{i}" for i in range(46)]})
    with pytest.raises(ValueError):
        universe.resolve_universe({"preset": "custom", "included": ["BAD TICKER!"]})
    with pytest.raises(ValueError):
        universe.resolve_universe({"preset": "curated", "focus": {"GLD": "ultra"}})


def test_open_positions_take_strictly_highest_priority_above_high_focus():
    symbols = ["GLD", "SLV", "SPY", "QQQ", "TLT"]
    focus_map = {"GLD": "high", "SLV": "high", "SPY": "normal", "QQQ": "normal", "TLT": "low"}
    # Even a low-focus ticker in an open position sorts strictly ahead of high-focus flat tickers.
    ordered = universe.prioritize_symbols(symbols, held_symbols={"TLT"}, focus_map=focus_map)
    assert ordered[0] == "TLT"
    assert ordered[1:3] == ["GLD", "SLV"]
    assert ordered[3:] == ["SPY", "QQQ"]


def test_ticker_ranking_focus_boost_respects_hard_gates_and_open_position_priority():
    now = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
    base_metrics = dict(dollar_volume=10_000_000, relative_volume=1.5, spread_pct=0.04, atr_pct=1.0,
                        relative_strength_pct=0.5, score=5.0)
    gld = {"symbol": "GLD", **base_metrics}
    spy = {"symbol": "SPY", **base_metrics}
    tlt = {"symbol": "TLT", **base_metrics}
    wide_high = {"symbol": "WIDE", **base_metrics, "spread_pct": 1.25}  # fails spread gate > 0.75%

    ranked = ticker_ranking.rank_instruments(
        [spy, gld, tlt, wide_high],
        held_symbols=["TLT"],
        focus_map={"GLD": "high", "SPY": "normal", "TLT": "low", "WIDE": "high"},
        prioritize_held=True,
        now=now,
    )
    eligible = [r for r in ranked if not r["excluded"]]
    excluded = [r for r in ranked if r["excluded"]]

    # Open position (TLT) sorts strictly first even with low focus; next is high-focus GLD ahead of normal SPY.
    assert [r["symbol"] for r in eligible] == ["TLT", "GLD", "SPY"]
    assert eligible[0]["in_position"] is True
    assert eligible[1]["composite_score"] > eligible[2]["composite_score"]
    assert eligible[1]["factors"]["focus_delta"] == 12.0
    # Hard spread gate is NEVER bypassed by high focus.
    assert [r["symbol"] for r in excluded] == ["WIDE"]
