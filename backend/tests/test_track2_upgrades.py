"""Prompt 99 Track 2 upgrade tests: staged winner trimming, expanded strategy catalog,
new legacy intraday playbooks, multi-sleeve breakout sleeve, and IV/delta-aware options."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import math
import pytest

from backend import backtest, exits, indicators, legacy_intraday, multi_sleeve, option_strategy, risk, signal_core, signal_params
from backend.timeframes import EASTERN


def _bars(count=120, *, step=0.25, wave=0.4, base=100.0):
    t0 = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    out = []
    px = base
    for i in range(count):
        nxt = max(5.0, px + step + wave * math.sin(i / 2.5))
        out.append({
            "timestamp": (t0 + timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "open": round(px, 4),
            "high": round(max(px, nxt) + 0.6, 4),
            "low": round(min(px, nxt) - 0.5, 4),
            "close": round(nxt, 4),
            "volume": 500_000 + i * 2_000,
            "ended": True,
        })
        px = nxt
    return out


def test_new_signals_are_causal_bounded_and_have_backtest_parity():
    bars = _bars(140)
    for name in ("supertrend", "ema_pullback", "nr7_breakout", "rs_leader"):
        pts = indicators.evaluate_signal(name, bars)
        assert len(pts) == len(bars)
        assert all(p["signal"] in (-1, 0, 1) for p in pts)
        spec = signal_params.to_spec(name, {})
        _, _, bt = backtest.signal_series(name, bars, {})
        live = [indicators.evaluate_strategy(spec, bars[:i + 1])["signal"] for i in range(len(bars))]
        assert live == bt, f"Parity mismatch on {name}"

    for combo in ("SUPERTREND+ADX", "PULLBACK+VWAP", "NR7+ADX", "RS+EMA"):
        assert combo in signal_core.runnable_strategies()
        res = indicators.evaluate_strategy(combo, bars)
        assert res["signal"] in (-1, 0, 1)


def test_trim_presets_and_single_share_safety_floor():
    p = exits.apply_trim_preset(exits.default_profile("intraday"), "conservative_lock")
    assert p.scale_out == ((0.75, 0.45), (1.35, 0.35))
    assert p.breakeven_after_r == 0.75
    assert p.trail_atr is not None

    # 10-share position trims cleanly in two stages leaving a 2-share trailing runner.
    s0 = exits.open_state(p, "long", 100.0, 10, 1.0)
    a1, s1 = exits.step(p, s0, {"open": 100.5, "high": 102.0, "low": 100.2, "close": 101.8}, {"atr": 1.0})
    assert any(a.kind == "reduce" and a.quantity == 4 for a in a1)
    assert s1.remaining_quantity == 6

    # 1-share position never removes shares (floors to 0 reduce) and still ratchets breakeven stop safely.
    one = exits.open_state(p, "long", 100.0, 1, 1.0)
    a_one, s_one = exits.step(p, one, {"open": 100.5, "high": 102.0, "low": 100.2, "close": 101.8}, {"atr": 1.0})
    assert all((a.quantity or 0) == 0 for a in a_one if a.kind == "reduce")
    assert s_one.remaining_quantity == 1
    assert s_one.stop >= 100.0


def test_legacy_intraday_new_playbooks_and_staged_trim_profiles():
    assert set(legacy_intraday.ALL_STRATEGY_IDS) >= {
        "open_dip_reclaim", "gap_and_go", "squeeze_breakout", "vwap_trend_pullback",
        "ibs_flush_snapback", "orb_retest", "power_hour_continuation", "vwap_band_reversion",
    }
    cfg = legacy_intraday.resolve_config({"tier": "very_high"})
    for pb in legacy_intraday.ALL_STRATEGY_IDS:
        prof = legacy_intraday.strategy_exit_profile(pb, "intraday", cfg)
        assert prof.scale_out, f"{pb} should stage-trim winners"
        assert prof.breakeven_after_r is not None
        assert prof.trail_atr is not None
        assert prof.flatten == "session_close"


def test_multi_sleeve_breakout_sleeve_and_trim_preset():
    cfg = multi_sleeve.resolve_config("balanced", {"breakout_sleeve_enabled": True, "trim_preset": "conservative_lock"})
    assert cfg.breakout_sleeve_enabled is True
    assert cfg.breakout_budget > 0
    prof = multi_sleeve.sleeve_profile("breakout_continuation", cfg)
    assert prof.scale_out == ((0.75, 0.45), (1.35, 0.35))


def test_option_contract_scoring_staged_trimming_and_vertical_spread():
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    ms_now = risk.to_ms(now)
    # Two calls: one clean high-delta liquid contract, one wide-spread high-theta OTM contract.
    good = dict(symbol="SPY270115C00580000", expiry="2027-01-15", kind="CALL", strike=580.0, delta=0.68,
                theta=-0.06, bid=9.90, ask=10.00, bid_size=50, ask_size=50, open_interest=3000, volume=1500,
                quote_time_ms=ms_now, recv_ts_ms=ms_now)
    cap = dict(symbol="SPY270115C00595000", expiry="2027-01-15", kind="CALL", strike=595.0, delta=0.31,
               theta=-0.05, bid=3.80, ask=3.90, bid_size=40, ask_size=40, open_interest=2000, volume=900,
               quote_time_ms=ms_now, recv_ts_ms=ms_now)
    wide = dict(symbol="SPY270115C00605000", expiry="2027-01-15", kind="CALL", strike=605.0, delta=0.18,
                theta=-0.12, bid=1.20, ask=1.35, bid_size=10, ask_size=10, open_interest=250, volume=150,
                quote_time_ms=ms_now, recv_ts_ms=ms_now)

    assert option_strategy.score_contract(good, 585.0, horizon="swing", iv_rank=70.0) > option_strategy.score_contract(wide, 585.0, horizon="swing", iv_rank=70.0)

    # Vertical spread caps max risk to net debit when IV is elevated.
    spread = option_strategy.build_vertical_spread(
        [good, cap, wide], "CALL", 585.0, now=now, equity=50_000.0, risk_pct=0.02, buying_power=50_000.0, iv_rank=75.0,
    )
    assert spread is not None
    assert spread["structure"] == "bull_call_spread"
    assert spread["net_debit"] == pytest.approx(6.20, abs=0.01)
    assert spread["max_profit"] == pytest.approx(8.80, abs=0.01)
    assert spread["quantity"] >= 1

    # Multi-contract option staged trimming + single-contract breakeven ratchet.
    plan = risk.build_exit_plan(5.00, stop_pct=0.35, trail_pct=0.18, expiry="2027-01-15", now=now)
    plan = risk.ExitPlan(**{**plan.__dict__, "scale_out": ((0.30, 0.40), (0.65, 0.35))})
    dec = risk.evaluate_exit_with_trim(plan, {"bid": 6.60, "ask": 6.70, "last": 6.65}, quantity=5, original_quantity=5, now=now)
    assert dec.action == "reduce" and dec.reason == "scale_out" and dec.reduce_quantity == 2 and dec.levels_done == 1

    single = risk.evaluate_exit_with_trim(plan, {"bid": 6.60, "ask": 6.70, "last": 6.65}, quantity=1, original_quantity=1, now=now)
    assert single.action == "hold" and single.levels_done == 1 and single.active_stop >= 5.00
