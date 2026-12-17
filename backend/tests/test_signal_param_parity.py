"""Live/backtest parity for every bounded sweep strategy variant (owner item: live rsi and macd parity).

The live engine evaluates ``indicators.evaluate_strategy(signal_params.to_spec(...), bars[:i + 1])`` on each completed
candle; the sweep scores ``backtest.signal_series(family, bars, params)``. Both must give the same vote on every bar,
including the warmup bars (both say 0 until every component is ready)."""

from datetime import UTC, datetime, timedelta
import math

import pytest

from backend import backtest, indicators, signal_params, sweep
from backend.backtest import signal_series


def synthetic_bars():
    """Three intraday sessions: a trending day, a choppy day after a gap up, and a gap-down drift day."""
    bars = []
    days = [datetime(2026, 12, 14, 14, 30, tzinfo=UTC) + timedelta(days=offset) for offset in range(3)]
    previous = 100.0
    for day_index, opened in enumerate(days):
        if day_index == 1:
            previous += 3.5                       # overnight gap up
        elif day_index == 2:
            previous -= 7.0                       # overnight gap down
        for minute in range(60):
            if day_index == 0:
                move = 0.18 + (0.05 if minute % 7 == 0 else 0)
            elif day_index == 1:
                move = (0.65 if minute % 4 < 2 else -0.7) + (0.04 if minute % 9 == 0 else 0)
            else:
                move = -0.16 + (0.45 if minute in (12, 31, 48) else 0)
            close = previous + move
            spread = 0.35 + (minute % 5) * 0.03
            bars.append({
                "timestamp": (opened + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z"),
                "open": previous,
                "high": max(previous, close) + spread,
                "low": min(previous, close) - spread * 0.8,
                "close": close,
                "volume": 900 + day_index * 100 + minute * 11,
                "ended": True,
            })
            previous = close
    return bars


def daily_bars(count=330):
    """Weekday daily bars: a long uptrend with sharp 2-3 day pullbacks, a gap-down leg and a choppy stretch."""
    bars, close, day = [], 100.0, datetime(2025, 6, 2, 14, 30, tzinfo=UTC)
    while len(bars) < count:
        if day.weekday() < 5:
            i = len(bars)
            if i % 17 in (14, 15, 16):
                move = -2.5                                   # pullback: RSI(2)/RSI(3) oversold above the SMA
            elif 220 <= i < 235:
                move = -1.6 if i != 220 else -9.0             # gap-down leg below the trend filter
            elif 260 <= i < 290:
                move = 1.8 * math.sin(i * 1.3)                # chop
            else:
                move = 0.8
            opened = close + (move * 0.5 if abs(move) > 5 else 0)
            new = max(5.0, close + move)
            bars.append({"timestamp": day.isoformat().replace("+00:00", "Z"), "open": opened,
                         "high": max(opened, new) + 0.6, "low": min(opened, new) - 0.6, "close": new,
                         "volume": 1_000_000 + i * 1000, "ended": True})
            close = new
        day += timedelta(days=1)
    return bars


def live_votes(spec, bars):
    return [indicators.evaluate_strategy(spec, bars[:index + 1])["signal"] for index in range(len(bars))]


def test_parameter_table_covers_every_sweep_family():
    assert set(sweep.FAMILIES) <= set(signal_params.PARAM_FAMILIES)


def test_parameter_table_matches_the_backtest_bounds():
    """Same types, ranges, defaults and ordered pairs as backtest.clamp_settings: a scored value is used verbatim."""
    components = {definition["component"]: family for family, definition in signal_params.PARAM_FAMILIES.items()
                  if definition["component"]}
    for component, bounds in backtest.PARAM_BOUNDS.items():
        assert component in components, f"signal_params has no entry for backtest component {component}"
        definition = signal_params.PARAM_FAMILIES[components[component]]
        assert definition["fields"] == bounds, component
        pair = backtest.ORDERED_PAIRS.get(component)
        assert tuple(definition["ordered"]) == ((pair,) if pair else ()), component


def test_live_specs_match_backtest_signals_bar_for_bar_after_warmup():
    bars = synthetic_bars()
    traded = 0
    for family, variants in sweep.FAMILIES.items():
        for variant, params in enumerate(variants):
            spec = signal_params.to_spec(family, params)
            _, settings, expected = signal_series(family, bars, params)
            if spec.get("components") == [family]:
                assert spec["settings"][family] == {**signal_params.normalize(family, {}), **settings[family]}
            actual = live_votes(spec, bars)
            assert actual == expected, f"{family} variant {variant} diverged"
            traded += any(expected)
    assert traded >= 8, "the synthetic bars must make most variants vote"


RSI_REVERSION_VARIANTS = (
    {"rsi_reversion": {"period": 2, "oversold": 10, "overbought": 90, "trend_sma": 200}},
    {"rsi_reversion": {"period": 3, "oversold": 15, "overbought": 85, "trend_sma": 100}},
)


def test_rsi_reversion_live_matches_backtest_on_daily_bars():
    if not hasattr(indicators, "rsi_reversion_signal") or "rsi_reversion" not in indicators.list_signals():
        pytest.skip("indicators.rsi_reversion_signal is not in this tree yet (merged with calib-history); "
                    "the coordinator runs this case after the merge.")
    bars = daily_bars()
    for variant, params in enumerate(RSI_REVERSION_VARIANTS):
        spec = signal_params.to_spec("rsi_reversion", params)
        assert spec["settings"]["rsi_reversion"] == {
            key: float(value) if key in ("oversold", "overbought") else value
            for key, value in params["rsi_reversion"].items()}
        _, _, expected = signal_series("rsi_reversion", bars, params)
        actual = live_votes(spec, bars)
        assert actual == expected, f"rsi_reversion variant {variant} diverged"
        assert 1 in expected and -1 in expected, f"rsi_reversion variant {variant} never voted both ways"
