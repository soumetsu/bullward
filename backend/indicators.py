"""Completed-candle indicator registry and saved configurations."""

from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
import math
import sqlite3
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, FiniteFloat, StringConstraints
from .timeframes import EASTERN, INTERVAL_MINUTES, session_bounds

Window = Annotated[int, Field(strict=True, gt=0)]


class IndicatorSettings(BaseModel):
    window: Window


class FixedSettings(BaseModel, extra="forbid"):
    pass


class IndicatorConfig(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    type: str
    settings: IndicatorSettings | FixedSettings = Field(default_factory=FixedSettings)


class IndicatorCandle(BaseModel):
    timestamp: str
    close: FiniteFloat
    high: FiniteFloat
    low: FiniteFloat
    ended: bool
    volume: Annotated[FiniteFloat, Field(ge=0)] | None = None
    observed_minutes: int | None = None
    expected_minutes: int | None = None


class IndicatorRequest(BaseModel):
    short: Window
    long: Window
    candles: list[IndicatorCandle]
    interval: Literal["1m", "5m", "15m", "1h", "1d"] = "1m"
    include: list[Literal["ema", "rsi", "macd", "vwap"]] | None = None


class RollingMean:
    def __init__(self, length):
        self.length = length
        self.window = deque()
        self.total = Fraction(0)

    def add(self, value):
        self.window.append(value)
        self.total += value
        if len(self.window) > self.length:
            self.total -= self.window.popleft()
        return self.total / self.length if len(self.window) == self.length else None


class SmaPair:
    """Update once per completed close. Ties retain the previous nonzero side."""

    def __init__(self, short, long):
        if not 0 < short < long:
            raise ValueError("The short window must be smaller than the long window.")
        self.short = RollingMean(short)
        self.long = RollingMean(long)
        self.side = None

    def add(self, close):
        value = Fraction(str(close))
        short, long = self.short.add(value), self.long.add(value)
        crossover = None
        if long is not None and short != long:
            side = "up" if short > long else "down"
            if self.side and self.side != side:
                crossover = side
            self.side = side
        return short, long, crossover


def price_range(window):
    return Fraction(str(max(item.high for item in window))) - Fraction(str(min(item.low for item in window)))


# The default window is absent for indicators with fixed parameters.
TYPES = {
    "sma": ("Simple moving average", "price", 2),
    "range": ("Rolling price range", "price", 2),
    "ema": ("Exponential moving average (EMA)", "price", 20),
    "macd": ("Moving average convergence/divergence (MACD)", "price difference", None),
    "rsi": ("Relative strength index (RSI)", "index", 14),
    "vwap": ("Session VWAP", "price", None),
}

GUIDANCE = {
    "sma": (["15m", "1h", "1d"], "Average the last completed closes to follow the price trend."),
    "range": (["5m", "15m", "1h"], "Measure the distance between the highest high and lowest low in the window."),
    "ema": (["1h", "1d"], "Compare the close with its recent trend."),
    "macd": (["1h", "1d"], "Compare momentum using the 12/26 EMA difference, its 9-period signal and their histogram."),
    "rsi": (["15m", "1h", "1d"], "Read Wilder’s momentum oscillator on a 0–100 scale."),
    "vwap": (["1m", "5m", "15m"], "Compare price with the volume-weighted average since the regular-session open."),
}


def available_types():
    return [
        {"type": key, "label": label, "units": units,
         "settings": {"window": {"type": "integer", "minimum": 1, "default": default}} if default else {},
         **({"guidance": {"intervals": GUIDANCE[key][0], "use": GUIDANCE[key][1]}} if key in GUIDANCE else {})}
        for key, (label, units, default) in TYPES.items()
    ]


def values(candles, kind, length):
    if kind == "sma":
        mean = RollingMean(length)
        for item in candles:
            yield mean.add(Fraction(str(item.close))) if item.ended else None
        return
    window = deque(maxlen=min(length, len(candles)))
    for item in candles:
        if item.ended:
            window.append(item)
        yield price_range(window) if item.ended and len(window) == length else None


def ema(samples, length):
    count = 0
    total = 0.0
    average = None
    weight = 2 / (length + 1)
    for value in samples:
        if value is None:
            yield None
            continue
        if average is None:
            count += 1
            total += value
            if count == length:
                average = total / length
        else:
            average += weight * (value - average)
        yield average


def rsi(closes, length):
    previous = None
    changes = 0
    gain = loss = 0.0
    for close in closes:
        if close is None:
            yield None
            continue
        if previous is None:
            previous = close
            yield None
            continue
        change = close - previous
        previous = close
        changes += 1
        up, down = max(change, 0), max(-change, 0)
        if changes <= length:
            gain += up
            loss += down
            if changes < length:
                yield None
                continue
            gain /= length
            loss /= length
        else:
            gain += (up - gain) / length
            loss += (down - loss) / length
        yield 100 * gain / (gain + loss) if gain + loss else 50.0


def session_vwap(candles, interval):
    """Accumulate observed, complete volume bars and flag partial-session coverage."""
    day = expected = None
    duration = timedelta(minutes=INTERVAL_MINUTES[interval])
    for candle in candles:
        point = {"timestamp": candle.timestamp, "value": None}
        if interval == "1d" or not candle.ended:
            yield point
            continue
        start = datetime.fromisoformat(candle.timestamp)
        if start.utcoffset() is None:
            raise ValueError("VWAP candle times must include a timezone.")
        local_day = start.astimezone(EASTERN).date()
        bounds = session_bounds(local_day)
        if bounds is None or not bounds[0] <= start < bounds[1]:
            yield point
            continue
        if local_day != day:
            day, expected = local_day, bounds[0]
            weighted = volume = 0.0
            partial = False
        partial |= start != expected
        expected = min(start + duration, bounds[1])
        if candle.volume is None or candle.observed_minutes != candle.expected_minutes:
            partial = True
        else:
            weighted += (candle.high + candle.low + candle.close) / 3 * candle.volume
            volume += candle.volume
            if volume:
                point["value"] = weighted / volume
                if partial:
                    point["partial"] = True
        yield point


def macd_values(closes):
    line = [a - b if b is not None else None for a, b in zip(ema(closes, 12), ema(closes, 26))]
    signal = list(ema(line, 9))
    return line, signal, [a - b if b is not None else None for a, b in zip(line, signal)]


def trading_signal(mode, closes, short, long):
    if mode == "rsi":
        values = list(rsi(closes, 14))
        label, lower, upper = "RSI (14)", 30, 70
    elif mode == "ema":
        values = [a-b if b is not None else None for a,b in zip(ema(closes,short),ema(closes,long))]
        label, lower, upper = f"EMA ({short}) minus EMA ({long})", 0, 0
    elif mode == "macd":
        values = macd_values(closes)[2]
        label, lower, upper = "MACD histogram (12, 26, 9)", 0, 0
    else:
        raise ValueError("Unknown indicator strategy.")
    if len(values) < 2 or None in values[-2:]:
        return {"crossover": None, "ready": False, "explanation": f"Waiting for two completed {label} readings."}
    before, now = values[-2:]
    direction = "up" if before <= lower < now else "down" if before >= upper > now else None
    return {"crossover": direction, "ready": True, "previous": before, "current": now,
            "explanation": f"{label} moved from {before:.6g} to {now:.6g}. Buy above {lower} or sell below {upper} on a crossing."}


# The composable signal API below is deliberately independent of persistence and
# networking.  Every output at index i is calculated from bars[:i + 1] only.


@dataclass(frozen=True)
class _SignalBar:
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    timestamp: Any
    ended: bool


def _setting(settings, name, default):
    if settings is None:
        return default
    if not isinstance(settings, Mapping):
        raise TypeError("Signal settings must be a mapping.")
    return settings.get(name, default)


def _positive_int(settings, name, default):
    value = _setting(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value


def _number(settings, name, default):
    value = _setting(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number.")
    return float(value)


def _bar_value(bar, name, default=None):
    if isinstance(bar, Mapping):
        return bar.get(name, default)
    return getattr(bar, name, default)


def _normalize_signal_bars(bars):
    if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
        raise TypeError("bars must be a sequence of mappings or candle objects.")
    normalized = []
    for index, bar in enumerate(bars):
        close = _bar_value(bar, "close")
        if close is None:
            raise ValueError(f"Bar {index} is missing close.")
        raw = {
            "close": close,
            "open": _bar_value(bar, "open", close),
            "high": _bar_value(bar, "high", close),
            "low": _bar_value(bar, "low", close),
        }
        try:
            prices = {key: float(value) for key, value in raw.items()}
        except (TypeError, ValueError) as error:
            raise ValueError(f"Bar {index} contains a non-numeric price.") from error
        if not all(math.isfinite(value) for value in prices.values()):
            raise ValueError(f"Bar {index} contains a non-finite price.")
        if prices["high"] < prices["low"]:
            raise ValueError(f"Bar {index} high must not be below low.")
        raw_volume = _bar_value(bar, "volume")
        try:
            volume = None if raw_volume is None else float(raw_volume)
        except (TypeError, ValueError) as error:
            raise ValueError(f"Bar {index} contains non-numeric volume.") from error
        if volume is not None and (not math.isfinite(volume) or volume < 0):
            raise ValueError(f"Bar {index} volume must be finite and non-negative.")
        normalized.append(_SignalBar(
            open=prices["open"], high=prices["high"], low=prices["low"],
            close=prices["close"], volume=volume,
            timestamp=_bar_value(bar, "timestamp"), ended=bool(_bar_value(bar, "ended", True)),
        ))
    return normalized


def _point(signal, strength, reason, *, ready=True, value=None, regime=None, confidence=None):
    if signal not in (-1, 0, 1):
        raise ValueError("Signal votes must be -1, 0, or 1.")
    strength = min(1.0, max(0.0, float(strength)))
    confidence = strength if confidence is None else min(1.0, max(0.0, float(confidence)))
    result = {
        "signal": signal,
        "confidence": confidence if ready else 0.0,
        "strength": strength if ready else 0.0,
        "ready": bool(ready),
        "reason": reason,
        "value": value,
    }
    if regime is not None:
        result["regime"] = regime
    return result


def _warmup(label, count, required):
    return _point(0, 0, f"{label} needs {required} completed bars; {count} available.", ready=False)


def _incomplete(label):
    return _point(0, 0, f"{label} ignores the incomplete bar.", ready=False)


def _attach_bar(points, bars):
    return [
        {"index": index, "timestamp": bar.timestamp, **point}
        for index, (bar, point) in enumerate(zip(bars, points, strict=True))
    ]


def rsi_signal(bars, settings=None):
    """Return a directional Wilder RSI vote for every bar."""
    bars = _normalize_signal_bars(bars)
    period = _positive_int(settings, "period", 14)
    bullish = _number(settings, "bullish", 55)
    bearish = _number(settings, "bearish", 45)
    if not 0 <= bearish < bullish <= 100:
        raise ValueError("RSI thresholds must satisfy 0 <= bearish < bullish <= 100.")
    readings = list(rsi([bar.close if bar.ended else None for bar in bars], period))
    completed = 0
    points = []
    for bar, reading in zip(bars, readings, strict=True):
        if not bar.ended:
            points.append(_incomplete("RSI"))
            continue
        completed += 1
        if reading is None:
            points.append(_warmup("RSI", completed, period + 1))
            continue
        signal = 1 if reading >= bullish else -1 if reading <= bearish else 0
        strength = abs(reading - 50) / 50
        zone = "bullish" if signal > 0 else "bearish" if signal < 0 else "neutral"
        points.append(_point(
            signal, strength, f"RSI({period}) is {reading:.2f}, in the {zone} zone.",
            value=reading, confidence=min(1, abs(reading - 50) / 25),
        ))
    return _attach_bar(points, bars)


def _moving_average_cross_signal(bars, settings, kind):
    bars = _normalize_signal_bars(bars)
    short = _positive_int(settings, "short", 9 if kind == "EMA" else 20)
    long = _positive_int(settings, "long", 21 if kind == "EMA" else 50)
    if short >= long:
        raise ValueError("The short window must be smaller than the long window.")
    closes = [bar.close if bar.ended else None for bar in bars]
    if kind == "EMA":
        short_values, long_values = list(ema(closes, short)), list(ema(closes, long))
    else:
        short_mean, long_mean = RollingMean(short), RollingMean(long)
        short_values, long_values = [], []
        for close in closes:
            if close is None:
                short_values.append(None)
                long_values.append(None)
            else:
                value = Fraction(str(close))
                short_values.append(short_mean.add(value))
                long_values.append(long_mean.add(value))
    completed = 0
    points = []
    for bar, short_value, long_value in zip(bars, short_values, long_values, strict=True):
        if not bar.ended:
            points.append(_incomplete(f"{kind} cross"))
            continue
        completed += 1
        if long_value is None:
            points.append(_warmup(f"{kind} cross", completed, long))
            continue
        short_value, long_value = float(short_value), float(long_value)
        signal = 1 if short_value > long_value else -1 if short_value < long_value else 0
        gap = abs(short_value - long_value) / max(abs(bar.close), 1e-12)
        direction = "above" if signal > 0 else "below" if signal < 0 else "equal to"
        points.append(_point(
            signal, min(1, gap * 100),
            f"{kind}({short}) is {direction} {kind}({long}) ({short_value:.4g} vs {long_value:.4g}).",
            value={"short": short_value, "long": long_value},
            confidence=min(1, gap * 200),
        ))
    return _attach_bar(points, bars)


def ema_cross_signal(bars, settings=None):
    return _moving_average_cross_signal(bars, settings, "EMA")


def sma_cross_signal(bars, settings=None):
    return _moving_average_cross_signal(bars, settings, "SMA")


def _session_key(timestamp):
    if timestamp is None:
        return None
    if isinstance(timestamp, datetime):
        point = timestamp
    elif isinstance(timestamp, str):
        try:
            point = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("Signal bar timestamps must be ISO-8601 values.") from error
    else:
        raise ValueError("Signal bar timestamps must be datetimes or ISO-8601 strings.")
    return point.astimezone(EASTERN).date() if point.utcoffset() is not None else point.date()


def vwap_signal(bars, settings=None):
    """Compare each close with same-session typical-price VWAP."""
    bars = _normalize_signal_bars(bars)
    deadband = _number(settings, "deadband", 0)
    if deadband < 0:
        raise ValueError("deadband must be non-negative.")
    session = object()
    weighted = volume = 0.0
    points = []
    for bar in bars:
        key = _session_key(bar.timestamp)
        if key != session:
            session, weighted, volume = key, 0.0, 0.0
        if not bar.ended:
            points.append(_incomplete("VWAP"))
            continue
        if bar.volume is None:
            points.append(_point(0, 0, "VWAP needs volume for the current bar.", ready=False))
            continue
        typical = (bar.high + bar.low + bar.close) / 3
        weighted += typical * bar.volume
        volume += bar.volume
        if volume <= 0:
            points.append(_point(0, 0, "VWAP needs positive cumulative session volume.", ready=False))
            continue
        value = weighted / volume
        gap = (bar.close - value) / max(abs(value), 1e-12)
        signal = 1 if gap > deadband else -1 if gap < -deadband else 0
        position = "above" if signal > 0 else "below" if signal < 0 else "at"
        points.append(_point(
            signal, min(1, abs(gap) * 100),
            f"Close {bar.close:.4g} is {position} session VWAP {value:.4g}.",
            value=value, confidence=min(1, abs(gap) * 200),
        ))
    return _attach_bar(points, bars)


def macd_signal(bars, settings=None):
    bars = _normalize_signal_bars(bars)
    fast = _positive_int(settings, "fast", 12)
    slow = _positive_int(settings, "slow", 26)
    signal_period = _positive_int(settings, "signal", 9)
    if fast >= slow:
        raise ValueError("MACD fast must be smaller than slow.")
    closes = [bar.close if bar.ended else None for bar in bars]
    fast_values, slow_values = list(ema(closes, fast)), list(ema(closes, slow))
    line = [a - b if a is not None and b is not None else None for a, b in zip(fast_values, slow_values)]
    signal_values = list(ema(line, signal_period))
    completed = 0
    required = slow + signal_period - 1
    points = []
    for bar, macd_value, signal_value in zip(bars, line, signal_values, strict=True):
        if not bar.ended:
            points.append(_incomplete("MACD"))
            continue
        completed += 1
        if signal_value is None:
            points.append(_warmup("MACD", completed, required))
            continue
        histogram = macd_value - signal_value
        vote = 1 if histogram > 0 else -1 if histogram < 0 else 0
        scale = max(abs(macd_value), abs(signal_value), abs(bar.close) * 0.001, 1e-12)
        strength = min(1, abs(histogram) / scale)
        direction = "positive" if vote > 0 else "negative" if vote < 0 else "flat"
        points.append(_point(
            vote, strength, f"MACD histogram is {direction} at {histogram:.4g}.",
            value={"macd": macd_value, "signal": signal_value, "histogram": histogram},
            confidence=min(1, strength * 1.5),
        ))
    return _attach_bar(points, bars)


def orb_signal(bars, settings=None):
    """Vote when price is outside the first N completed bars' range."""
    bars = _normalize_signal_bars(bars)
    opening_bars = _positive_int(settings, "opening_bars", 15)
    session = object()
    count = 0
    range_high = range_low = None
    points = []
    for bar in bars:
        key = _session_key(bar.timestamp)
        if key != session:
            session, count, range_high, range_low = key, 0, None, None
        if not bar.ended:
            points.append(_incomplete("ORB"))
            continue
        if count < opening_bars:
            count += 1
            range_high = bar.high if range_high is None else max(range_high, bar.high)
            range_low = bar.low if range_low is None else min(range_low, bar.low)
            points.append(_warmup("ORB", count, opening_bars + 1))
            continue
        vote = 1 if bar.close > range_high else -1 if bar.close < range_low else 0
        width = max(range_high - range_low, 1e-12)
        distance = bar.close - range_high if vote > 0 else range_low - bar.close if vote < 0 else 0
        strength = min(1, max(0, distance) / width)
        state = "above" if vote > 0 else "below" if vote < 0 else "inside"
        points.append(_point(
            vote, strength, f"Close is {state} opening range {range_low:.4g}-{range_high:.4g}.",
            value={"high": range_high, "low": range_low},
            confidence=min(1, strength * 2),
        ))
    return _attach_bar(points, bars)


def _adx_readings(bars, period):
    """Yield Wilder ADX and directional indexes for normalized, chronological bars."""
    previous = None
    tr_values, plus_values, minus_values = deque(), deque(), deque()
    smooth_tr = smooth_plus = smooth_minus = None
    dx_seed = []
    adx_value = None
    for bar in bars:
        if not bar.ended:
            yield None
            continue
        if previous is None:
            previous = bar
            yield None
            continue
        upward = bar.high - previous.high
        downward = previous.low - bar.low
        plus_dm = upward if upward > downward and upward > 0 else 0.0
        minus_dm = downward if downward > upward and downward > 0 else 0.0
        true_range = max(bar.high - bar.low, abs(bar.high - previous.close), abs(bar.low - previous.close))
        previous = bar
        if smooth_tr is None:
            tr_values.append(true_range)
            plus_values.append(plus_dm)
            minus_values.append(minus_dm)
            if len(tr_values) < period:
                yield None
                continue
            smooth_tr, smooth_plus, smooth_minus = sum(tr_values), sum(plus_values), sum(minus_values)
        else:
            smooth_tr = smooth_tr - smooth_tr / period + true_range
            smooth_plus = smooth_plus - smooth_plus / period + plus_dm
            smooth_minus = smooth_minus - smooth_minus / period + minus_dm
        plus_di = 100 * smooth_plus / smooth_tr if smooth_tr else 0.0
        minus_di = 100 * smooth_minus / smooth_tr if smooth_tr else 0.0
        total_di = plus_di + minus_di
        dx = 100 * abs(plus_di - minus_di) / total_di if total_di else 0.0
        if adx_value is None:
            dx_seed.append(dx)
            if len(dx_seed) < period:
                yield None
                continue
            adx_value = sum(dx_seed) / period
        else:
            adx_value = ((period - 1) * adx_value + dx) / period
        yield adx_value, plus_di, minus_di


def adx_signal(bars, settings=None):
    """Return Wilder ADX trend direction, with explicit trend/range regime."""
    bars = _normalize_signal_bars(bars)
    period = _positive_int(settings, "period", 14)
    threshold = _number(settings, "threshold", 22)
    if not 0 <= threshold <= 100:
        raise ValueError("ADX threshold must be between 0 and 100.")
    points, completed = [], 0
    for bar, reading in zip(bars, _adx_readings(bars, period)):
        if not bar.ended:
            points.append(_incomplete("ADX"))
            continue
        completed += 1
        if reading is None:
            points.append(_warmup("ADX", completed, 2 * period))
            continue
        adx_value, plus_di, minus_di = reading
        regime = "trend" if adx_value >= threshold else "range"
        vote = 0
        if regime == "trend":
            vote = 1 if plus_di > minus_di else -1 if minus_di > plus_di else 0
        strength = adx_value / 100
        direction = "+DI" if vote > 0 else "-DI" if vote < 0 else "neither direction"
        points.append(_point(
            vote, strength, f"ADX({period}) is {adx_value:.2f}: {regime}; {direction} leads.",
            value={"adx": adx_value, "plus_di": plus_di, "minus_di": minus_di},
            regime=regime, confidence=min(1, abs(adx_value - threshold) / max(100 - threshold, threshold, 1)),
        ))
    return _attach_bar(points, bars)


EXIT_REGIME_LOOKBACK = 80


def exit_regimes(bars, *, latest_only=False):
    """Causal Wilder ADX(14) with a 22 threshold, independent of entry strategy settings.

    Each value uses at most the last 80 bars, so a longer research history cannot change the
    value seen by a running engine. Fewer than 28 completed bars or an incomplete current
    bar yield 'unknown'.
    """
    if latest_only:
        bars = bars[-EXIT_REGIME_LOOKBACK:]
    bars = _normalize_signal_bars(bars)
    first = len(bars) - 1 if latest_only and bars else 0
    labels = []
    for index in range(first, len(bars)):
        label = "unknown"
        if index >= 27 and bars[index].ended:
            first_in_window = max(0, index + 1 - EXIT_REGIME_LOOKBACK)
            reading = None
            for reading in _adx_readings(bars[first_in_window:index + 1], 14):
                pass
            if reading is not None:
                label = "trend" if reading[0] >= 22 else "range"
        labels.append(label)
    return labels


def rsi_reversion_signal(bars, settings=None):
    """Short-RSI mean reversion (Connors-style RSI(2)) for daily swing bars, with an optional trend filter.

    Settings (flat numbers): period (int, default 2), oversold (default 10), overbought (default 90),
    trend_sma (int, default 200; 0 or 1 turns the filter off).
      +1  RSI(period) <= oversold on a completed bar AND (no filter OR close > SMA(trend_sma)): buy the pullback.
      -1  RSI(period) >= overbought on a completed bar: the exit vote for a long (a short entry only when the
          caller allows shorts; the trend filter gates long entries only).
       0  otherwise (hold whatever is open).
    Every value uses completed bars up to and including its own bar; nothing looks ahead."""
    bars = _normalize_signal_bars(bars)
    period = _positive_int(settings, "period", 2)
    oversold = _number(settings, "oversold", 10)
    overbought = _number(settings, "overbought", 90)
    trend = _setting(settings, "trend_sma", 200)
    if isinstance(trend, bool) or not isinstance(trend, int) or trend < 0:
        raise ValueError("trend_sma must be a non-negative integer (0 turns the filter off).")
    if not 0 <= oversold < overbought <= 100:
        raise ValueError("RSI reversion thresholds must satisfy 0 <= oversold < overbought <= 100.")
    use_trend = trend >= 2
    closes = [bar.close if bar.ended else None for bar in bars]
    readings = list(rsi(closes, period))
    mean = RollingMean(trend) if use_trend else None
    completed = 0
    points = []
    for bar, reading in zip(bars, readings, strict=True):
        if not bar.ended:
            points.append(_incomplete("RSI reversion"))
            continue
        completed += 1
        average = mean.add(Fraction(str(bar.close))) if use_trend else None
        required = max(period + 1, trend if use_trend else 0)
        if reading is None or (use_trend and average is None):
            points.append(_warmup("RSI reversion", completed, required))
            continue
        above = (not use_trend) or bar.close > float(average)
        if reading >= overbought:
            signal, why = -1, f"RSI({period}) is {reading:.2f}, at or above {overbought:g}: overbought, exit."
        elif reading <= oversold and above:
            signal, why = 1, f"RSI({period}) is {reading:.2f}, at or below {oversold:g}: oversold pullback."
        elif reading <= oversold:
            signal, why = 0, f"RSI({period}) is {reading:.2f} (oversold) but the close is below SMA({trend})."
        else:
            signal, why = 0, f"RSI({period}) is {reading:.2f}, between {oversold:g} and {overbought:g}."
        depth = (oversold - reading) / max(oversold, 1e-9) if signal > 0 else (
            (reading - overbought) / max(100 - overbought, 1e-9) if signal < 0 else 0.0)
        points.append(_point(signal, min(1.0, 0.5 + 0.5 * depth) if signal else 0.0, why,
                             value={"rsi": reading, "trend_sma": float(average) if use_trend else None}))
    return _attach_bar(points, bars)


def donchian_breakout_signal(bars, settings=None):
    """Causal Donchian channel breakout with optional EMA trend filter (zero look-ahead).

    Compares each completed bar's close strictly against the PRIOR ``entry_period`` highs and
    PRIOR ``exit_period`` lows (excluding the current bar so highs/lows never look ahead):
      +1  close > max(prior entry_period highs) and (no trend filter or close > EMA(trend_ema))
      -1  close < min(prior exit_period lows)
    Otherwise holds the prior directional state once active (0 before first breakout).
    """
    bars = _normalize_signal_bars(bars)
    entry_period = _positive_int(settings, "entry_period", 20)
    exit_period = _positive_int(settings, "exit_period", 10)
    if exit_period >= entry_period:
        raise ValueError("Donchian exit_period must be smaller than entry_period.")
    trend_ema = _setting(settings, "trend_ema", 50)
    if isinstance(trend_ema, bool) or not isinstance(trend_ema, int) or trend_ema < 0:
        raise ValueError("trend_ema must be a non-negative integer (0 turns the filter off).")
    use_trend = trend_ema >= 2
    closes = [bar.close if bar.ended else None for bar in bars]
    ema_values = list(ema(closes, trend_ema)) if use_trend else [None] * len(bars)
    prior_highs, prior_lows = deque(maxlen=entry_period), deque(maxlen=exit_period)
    required = max(entry_period + 1, exit_period + 1, trend_ema if use_trend else 0)
    completed = 0
    state = 0
    points = []
    for bar, trend_val in zip(bars, ema_values, strict=True):
        if not bar.ended:
            points.append(_incomplete("Donchian breakout"))
            continue
        completed += 1
        if len(prior_highs) < entry_period or len(prior_lows) < exit_period or (use_trend and trend_val is None):
            prior_highs.append(bar.high)
            prior_lows.append(bar.low)
            points.append(_warmup("Donchian breakout", completed, required))
            continue
        upper = max(prior_highs)
        lower = min(prior_lows)
        above_trend = (not use_trend) or bar.close > trend_val
        if bar.close > upper and above_trend:
            state = 1
            why = f"Close {bar.close:.4g} broke above {entry_period}-bar high {upper:.4g}."
        elif bar.close < lower:
            state = -1
            why = f"Close {bar.close:.4g} broke below {exit_period}-bar low {lower:.4g}."
        else:
            why = (f"Holding {'long' if state > 0 else 'short' if state < 0 else 'neutral'} inside "
                   f"Donchian channel {lower:.4g}-{upper:.4g}.")
        width = max(upper - lower, abs(bar.close) * 0.001, 1e-12)
        dist = max(0.0, bar.close - upper) if state > 0 else max(0.0, lower - bar.close) if state < 0 else 0.0
        strength = min(1.0, 0.4 + 0.6 * min(1.0, dist / width)) if state else 0.0
        points.append(_point(
            state, strength, why,
            value={"upper": upper, "lower": lower, "trend_ema": trend_val if use_trend else None},
            confidence=min(1.0, 0.5 + 0.5 * strength) if state else 0.0,
        ))
        prior_highs.append(bar.high)
        prior_lows.append(bar.low)
    return _attach_bar(points, bars)


# --- Experimental research signals (kept out of automatic recommendations until validated) ---

def keltner_breakout_signal(bars, settings=None):
    """Experimental volatility-channel breakout using EMA +/- atr_mult * Wilder ATR."""
    bars = _normalize_signal_bars(bars)
    period = _positive_int(settings, "period", 20)
    atr_mult = _number(settings, "atr_mult", 1.5)
    if atr_mult <= 0:
        raise ValueError("Keltner atr_mult must be positive.")
    closes = [bar.close if bar.ended else None for bar in bars]
    ema_values = list(ema(closes, period))
    prev_close = None
    tr_seed, atr_val = [], None
    completed = 0
    state = 0
    points = []
    for bar, mid in zip(bars, ema_values, strict=True):
        if not bar.ended:
            points.append(_incomplete("Keltner breakout"))
            continue
        completed += 1
        tr = (bar.high - bar.low) if prev_close is None else max(
            bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close))
        prev_close = bar.close
        if atr_val is None:
            tr_seed.append(tr)
            if len(tr_seed) == period:
                atr_val = sum(tr_seed) / period
        else:
            atr_val = (atr_val * (period - 1) + tr) / period
        if mid is None or atr_val is None or atr_val <= 0:
            points.append(_warmup("Keltner breakout", completed, period))
            continue
        upper, lower = mid + atr_mult * atr_val, mid - atr_mult * atr_val
        if bar.close > upper:
            state = 1
            why = f"Close {bar.close:.4g} broke above upper Keltner band {upper:.4g}."
        elif bar.close < lower:
            state = -1
            why = f"Close {bar.close:.4g} broke below lower Keltner band {lower:.4g}."
        elif bar.close < mid and state == 1:
            state = 0
            why = f"Close {bar.close:.4g} returned below Keltner midline {mid:.4g}."
        else:
            why = f"Close {bar.close:.4g} vs Keltner band {lower:.4g}-{upper:.4g}."
        strength = min(1.0, abs(bar.close - mid) / max(atr_mult * atr_val, 1e-12)) if state else 0.0
        points.append(_point(state, strength, why, value={"mid": mid, "upper": upper, "lower": lower}))
    return _attach_bar(points, bars)


def volume_trend_signal(bars, settings=None):
    """Experimental volume-confirmed EMA trend continuation (strictly prior average volume)."""
    bars = _normalize_signal_bars(bars)
    short = _positive_int(settings, "short", 10)
    long = _positive_int(settings, "long", 30)
    if short >= long:
        raise ValueError("Volume trend short window must be smaller than long window.")
    vol_window = _positive_int(settings, "vol_window", 20)
    rvol_min = _number(settings, "rvol_min", 1.2)
    closes = [bar.close if bar.ended else None for bar in bars]
    fast_vals, slow_vals = list(ema(closes, short)), list(ema(closes, long))
    prior_vols = deque(maxlen=vol_window)
    required = max(long, vol_window + 1)
    completed = 0
    state = 0
    points = []
    for bar, fast, slow in zip(bars, fast_vals, slow_vals, strict=True):
        if not bar.ended:
            points.append(_incomplete("Volume trend"))
            continue
        completed += 1
        vol = float(bar.volume or 0.0)
        if fast is None or slow is None or len(prior_vols) < vol_window:
            prior_vols.append(vol)
            points.append(_warmup("Volume trend", completed, required))
            continue
        avg_vol = sum(prior_vols) / vol_window
        rvol = (vol / avg_vol) if avg_vol > 0 else 1.0
        if fast > slow and bar.close > fast:
            if state == 1 or rvol >= rvol_min:
                state = 1
                why = f"Uptrend EMA({short}/{long}) confirmed with {rvol:.2f}x relative volume."
            else:
                why = f"Uptrend EMA({short}/{long}) lacks volume confirmation ({rvol:.2f}x < {rvol_min:g}x)."
        elif fast < slow:
            state = -1
            why = f"EMA({short}) crossed below EMA({long}) (relative volume {rvol:.2f}x)."
        else:
            state = 0
            why = f"Trend paused between EMA({short}) and EMA({long})."
        strength = min(1.0, abs(fast - slow) / max(abs(bar.close) * 0.01, 1e-12)) if state else 0.0
        points.append(_point(state, strength, why, value={"fast": fast, "slow": slow, "rvol": round(rvol, 3)}))
        prior_vols.append(vol)
    return _attach_bar(points, bars)


def bb_reversion_signal(bars, settings=None):
    """Experimental Bollinger Band z-score mean reversion with optional long-SMA trend filter."""
    bars = _normalize_signal_bars(bars)
    period = _positive_int(settings, "period", 20)
    entry_z = _number(settings, "entry_z", 1.75)
    exit_z = _number(settings, "exit_z", 0.5)
    trend_sma = _setting(settings, "trend_sma", 150)
    if entry_z <= 0 or isinstance(trend_sma, bool) or not isinstance(trend_sma, int) or trend_sma < 0:
        raise ValueError("Invalid Bollinger reversion parameters.")
    use_trend = trend_sma >= 2
    window = deque(maxlen=period)
    trend = RollingMean(trend_sma) if use_trend else None
    required = max(period, trend_sma if use_trend else 0)
    completed = 0
    state = 0
    points = []
    for bar in bars:
        if not bar.ended:
            points.append(_incomplete("Bollinger reversion"))
            continue
        completed += 1
        window.append(bar.close)
        trend_val = trend.add(Fraction(str(bar.close))) if use_trend else None
        if len(window) < period or (use_trend and trend_val is None):
            points.append(_warmup("Bollinger reversion", completed, required))
            continue
        mean = sum(window) / period
        sd = math.sqrt(sum((x - mean) ** 2 for x in window) / period)
        if sd <= 1e-12:
            points.append(_point(0, 0.0, "Zero Bollinger variance; holding neutral."))
            continue
        z = (bar.close - mean) / sd
        above_trend = (not use_trend) or bar.close > float(trend_val)
        if z <= -entry_z and above_trend:
            state = 1
            why = f"Bollinger z-score {z:.2f} <= -{entry_z:g} above trend filter."
        elif z >= exit_z or (use_trend and bar.close < float(trend_val)):
            state = -1
            why = f"Bollinger z-score {z:.2f} reached exit threshold {exit_z:g} or broke trend."
        else:
            why = f"Bollinger z-score {z:.2f} inside neutral band."
        points.append(_point(state, min(1.0, abs(z) / max(entry_z, 1.0)) if state else 0.0, why,
                             value={"z": round(z, 3), "mid": mean, "std": sd}))
    return _attach_bar(points, bars)


def supertrend_signal(bars, settings=None):
    """Causal ATR Supertrend band flip: volatility-adaptive trend following (Prompt 99)."""
    bars = _normalize_signal_bars(bars)
    period = _positive_int(settings, "period", 10)
    mult = _number(settings, "multiplier", 3.0)
    if mult <= 0:
        raise ValueError("Supertrend multiplier must be positive.")
    trs = deque(maxlen=period)
    prev_close = None
    final_upper = final_lower = None
    direction = 0
    completed = 0
    points = []
    for bar in bars:
        if not bar.ended:
            points.append(_incomplete("Supertrend"))
            continue
        completed += 1
        tr = bar.high - bar.low if prev_close is None else max(
            bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close)
        )
        trs.append(tr)
        if len(trs) < period:
            prev_close = bar.close
            points.append(_warmup("Supertrend", completed, period))
            continue
        atr = sum(trs) / period
        hl2 = (bar.high + bar.low) / 2.0
        basic_upper = hl2 + mult * atr
        basic_lower = hl2 - mult * atr
        if final_upper is None or final_lower is None or prev_close is None:
            final_upper, final_lower = basic_upper, basic_lower
            direction = 1 if bar.close >= hl2 else -1
        else:
            final_upper = basic_upper if (basic_upper < final_upper or prev_close > final_upper) else final_upper
            final_lower = basic_lower if (basic_lower > final_lower or prev_close < final_lower) else final_lower
            if direction == 1 and bar.close < final_lower:
                direction = -1
            elif direction == -1 and bar.close > final_upper:
                direction = 1
        band = final_lower if direction == 1 else final_upper
        dist = abs(bar.close - band) / max(atr, 1e-9)
        strength = min(1.0, 0.50 + 0.25 * min(dist, 2.0))
        why = (f"Supertrend bullish above {band:.4g} (ATR {atr:.4g})."
               if direction == 1 else f"Supertrend bearish below {band:.4g} (ATR {atr:.4g}).")
        points.append(_point(direction, strength, why, value={"band": round(band, 4), "atr": round(atr, 4)},
                             regime="trend"))
        prev_close = bar.close
    return _attach_bar(points, bars)


def ema_pullback_signal(bars, settings=None):
    """Causal trend-continuation pullback to fast EMA inside fast>slow trend with short-RSI reset (Prompt 99)."""
    bars = _normalize_signal_bars(bars)
    fast_n = _positive_int(settings, "fast", 12)
    slow_n = _positive_int(settings, "slow", 30)
    rsi_n = _positive_int(settings, "rsi_period", 5)
    if fast_n >= slow_n:
        raise ValueError("EMA pullback fast window must be smaller than slow window.")
    closes = [b.close for b in bars if b.ended]
    fast_ema = list(ema(closes, fast_n))
    slow_ema = list(ema(closes, slow_n))
    rsi_vals = list(rsi(closes, rsi_n))
    idx = 0
    state = 0
    points = []
    for bar in bars:
        if not bar.ended:
            points.append(_incomplete("EMA pullback"))
            continue
        f, s, r = fast_ema[idx], slow_ema[idx], rsi_vals[idx]
        idx += 1
        if f is None or s is None or r is None:
            points.append(_warmup("EMA pullback", idx, slow_n))
            continue
        if f > s and bar.low <= f * 1.005 and bar.close > f and bar.close >= bar.open and r <= 62.0:
            state = 1
            strength = min(1.0, 0.70 + 0.30 * max(0.0, (62.0 - r) / 40.0))
            why = f"Uptrend pullback reclaimed EMA({fast_n})={f:.4g} above EMA({slow_n})={s:.4g} (RSI {r:.1f})."
        elif f < s and bar.high >= f * 0.995 and bar.close < f and bar.close <= bar.open and r >= 38.0:
            state = -1
            strength = min(1.0, 0.70 + 0.30 * max(0.0, (r - 38.0) / 40.0))
            why = f"Downtrend bounce rejected EMA({fast_n})={f:.4g} below EMA({slow_n})={s:.4g} (RSI {r:.1f})."
        elif f > s and bar.close > f:
            state = 1
            strength = 0.55
            why = f"Uptrend continuation above EMA({fast_n})={f:.4g} > EMA({slow_n})={s:.4g}."
        elif f < s and bar.close < f:
            state = -1
            strength = 0.55
            why = f"Downtrend continuation below EMA({fast_n})={f:.4g} < EMA({slow_n})={s:.4g}."
        else:
            strength = 0.35 if state else 0.0
            why = f"Holding EMA pullback stance ({'bullish' if state > 0 else 'bearish' if state < 0 else 'neutral'})."
        points.append(_point(state, strength, why, value={"fast": round(f, 4), "slow": round(s, 4), "rsi": round(r, 2)}))
    return _attach_bar(points, bars)


def nr7_breakout_signal(bars, settings=None):
    """Causal Narrow-Range-N volatility compression breakout above/below prior coil bar (Prompt 99)."""
    bars = _normalize_signal_bars(bars)
    window = _positive_int(settings, "window", 7)
    trend_n = _positive_int(settings, "trend_ema", 30)
    closes = [b.close for b in bars if b.ended]
    trend_vals = list(ema(closes, trend_n))
    ranges = deque(maxlen=window)
    coil_high = coil_low = None
    coil_ttl = 0
    idx = 0
    state = 0
    points = []
    for bar in bars:
        if not bar.ended:
            points.append(_incomplete("NR7 breakout"))
            continue
        tr_ema = trend_vals[idx]
        idx += 1
        bar_rng = max(0.0, bar.high - bar.low)
        if tr_ema is None or len(ranges) < window:
            ranges.append(bar_rng)
            points.append(_warmup("NR7 breakout", idx, max(window, trend_n)))
            continue
        fired = False
        if coil_ttl > 0 and coil_high is not None and coil_low is not None:
            if bar.close > coil_high and bar.close > tr_ema:
                state = 1
                fired = True
                why = f"NR{window} compression broke upward above {coil_high:.4g} with trend support."
            elif bar.close < coil_low and bar.close < tr_ema:
                state = -1
                fired = True
                why = f"NR{window} compression broke downward below {coil_low:.4g} below trend."
            coil_ttl = 0 if fired else coil_ttl - 1
        if not fired:
            if bar.close > tr_ema and bar.close >= bar.open:
                state = 1
                why = f"NR{window} bullish expansion above EMA({trend_n})={tr_ema:.4g}."
            elif bar.close < tr_ema and bar.close <= bar.open:
                state = -1
                why = f"NR{window} bearish expansion below EMA({trend_n})={tr_ema:.4g}."
            else:
                why = f"NR{window} tracking compression (range {bar_rng:.4g})."
        # Strictly causal: arm a new coil only from completed bar i for strictly LATER bars i+1..i+3.
        if bar_rng > 0 and bar_rng <= min(ranges):
            coil_high, coil_low, coil_ttl = bar.high, bar.low, 3
        ranges.append(bar_rng)
        points.append(_point(state, 0.82 if fired else (0.50 if state else 0.0), why,
                             value={"range": round(bar_rng, 4), "coil_armed": coil_ttl > 0}))
    return _attach_bar(points, bars)


def rs_leader_signal(bars, settings=None):
    """Causal rolling-high relative strength & momentum breakout above trend EMA (Prompt 99)."""
    bars = _normalize_signal_bars(bars)
    lookback = _positive_int(settings, "lookback", 15)
    trend_n = _positive_int(settings, "trend_ema", 30)
    closes = [b.close for b in bars if b.ended]
    trend_vals = list(ema(closes, trend_n))
    prior_highs = deque(maxlen=lookback)
    prior_lows = deque(maxlen=lookback)
    idx = 0
    state = 0
    points = []
    for bar in bars:
        if not bar.ended:
            points.append(_incomplete("RS leader"))
            continue
        tr_ema = trend_vals[idx]
        idx += 1
        if tr_ema is None or len(prior_highs) < lookback:
            prior_highs.append(bar.high)
            prior_lows.append(bar.low)
            points.append(_warmup("RS leader", idx, max(lookback, trend_n)))
            continue
        hi, lo = max(prior_highs), min(prior_lows)
        span = max(hi - lo, 1e-9)
        pos_in_range = (bar.close - lo) / span
        if bar.close >= hi and bar.close > tr_ema:
            state = 1
            strength = min(1.0, 0.70 + 0.30 * min(1.0, (bar.close - tr_ema) / max(tr_ema * 0.03, 1e-6)))
            why = f"Momentum leader breakout above {lookback}-bar high ({hi:.4g}) over EMA({trend_n})."
        elif bar.close <= lo or (state == 1 and bar.close < tr_ema):
            state = -1
            strength = 0.70
            why = f"Lost {lookback}-bar support or EMA({trend_n}) trend floor."
        else:
            strength = min(0.65, max(0.25, pos_in_range)) if state else 0.0
            why = f"Position in {lookback}-bar range {pos_in_range:.0%} vs EMA({trend_n})={tr_ema:.4g}."
        prior_highs.append(bar.high)
        prior_lows.append(bar.low)
        points.append(_point(state, strength, why, value={"high": round(hi, 4), "low": round(lo, 4)}))
    return _attach_bar(points, bars)


SIGNAL_REGISTRY = {
    "rsi": rsi_signal,
    "ema_cross": ema_cross_signal,
    "vwap": vwap_signal,
    "macd": macd_signal,
    "orb": orb_signal,
    "adx": adx_signal,
    "sma_cross": sma_cross_signal,
    "rsi_reversion": rsi_reversion_signal,
    "supertrend": supertrend_signal,
    "ema_pullback": ema_pullback_signal,
    "nr7_breakout": nr7_breakout_signal,
    "rs_leader": rs_leader_signal,
}

# Experimental signals stay available for explicit research/backtesting (allow_experimental=True)
# but are excluded from automatic strategy recommendations and default sweeps until validated on
# unseen out-of-sample periods (donchian_breakout beat trend MAs in 2014-2024 dev but trailed
# baseline sma_cross/ema_cross on the reserved unseen 2025-2026 holdout).
EXPERIMENTAL_SIGNAL_REGISTRY = {
    "donchian_breakout": donchian_breakout_signal,
    "keltner_breakout": keltner_breakout_signal,
    "volume_trend": volume_trend_signal,
    "bb_reversion": bb_reversion_signal,
}

# Style groups used to prevent correlated double-counting (e.g., EMA + SMA are both trend_ma)
# and to encourage diversified complementary active strategy sets.
STRATEGY_GROUPS = {
    "ema": "trend_ma", "ema_cross": "trend_ma",
    "sma": "trend_ma", "sma_cross": "trend_ma",
    "adx": "trend_directional", "EMA+MACD+ADX": "trend_directional",
    "supertrend": "trend_volatility", "SUPERTREND+ADX": "trend_volatility",
    "ema_pullback": "trend_pullback", "PULLBACK+VWAP": "trend_pullback",
    "donchian_breakout": "structure_breakout", "rs_leader": "structure_breakout", "RS+EMA": "structure_breakout",
    "macd": "momentum", "rsi": "momentum", "MACD+RSI": "momentum", "RSI+ADX": "momentum",
    "orb": "volatility_breakout", "ORB+VWAP": "volatility_breakout", "keltner_breakout": "volatility_breakout",
    "nr7_breakout": "volatility_breakout", "NR7+ADX": "volatility_breakout",
    "rsi_reversion": "mean_reversion", "bb_reversion": "mean_reversion", "RSI+EMA+VWAP": "mean_reversion",
    "vwap": "volume_flow", "volume_trend": "volume_flow",
}


def strategy_group(name):
    """Canonical style group for correlation/diversity checks (e.g. ema and sma share 'trend_ma')."""
    if not name:
        return "other"
    raw = str(name).strip()
    if raw in STRATEGY_GROUPS:
        return STRATEGY_GROUPS[raw]
    low = raw.lower().replace("-", "_").replace(" ", "_")
    return STRATEGY_GROUPS.get(low, "other")


def is_experimental(name):
    """True when a signal/strategy is experimental and must stay out of automatic recommendations."""
    if not name:
        return False
    low = str(name).strip().lower().replace("-", "_").replace(" ", "_")
    return low in EXPERIMENTAL_SIGNAL_REGISTRY


_SIGNAL_ALIASES = {
    "ema": "ema_cross", "ema_cross": "ema_cross", "emacross": "ema_cross",
    "sma": "sma_cross", "sma_cross": "sma_cross", "smacross": "sma_cross",
    "rsi": "rsi", "vwap": "vwap", "macd": "macd", "orb": "orb", "adx": "adx",
    "rsi_reversion": "rsi_reversion", "rsireversion": "rsi_reversion",
    "supertrend": "supertrend",
    "ema_pullback": "ema_pullback", "emapullback": "ema_pullback", "pullback": "ema_pullback",
    "nr7": "nr7_breakout", "nr7_breakout": "nr7_breakout", "nr7breakout": "nr7_breakout",
    "rs_leader": "rs_leader", "rsleader": "rs_leader", "rs": "rs_leader",
    "donchian": "donchian_breakout", "donchian_breakout": "donchian_breakout",
    "keltner": "keltner_breakout", "keltner_breakout": "keltner_breakout",
    "volume_trend": "volume_trend", "vol_trend": "volume_trend",
    "bb_reversion": "bb_reversion", "bollinger_reversion": "bb_reversion",
}


def _signal_name(name, *, allow_experimental=False):
    if not isinstance(name, str):
        raise TypeError("Signal names must be strings.")
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    try:
        canonical = _SIGNAL_ALIASES[key]
    except KeyError as error:
        raise ValueError(f"Unknown signal '{name}'.") from error
    if canonical in EXPERIMENTAL_SIGNAL_REGISTRY and not allow_experimental:
        raise ValueError(f"Signal '{canonical}' is experimental and not enabled for automatic recommendations.")
    return canonical


def list_signals(*, include_experimental=False):
    """List canonical names accepted by evaluate_signal() (validated defaults only unless opted in)."""
    if include_experimental:
        return [*SIGNAL_REGISTRY, *EXPERIMENTAL_SIGNAL_REGISTRY]
    return list(SIGNAL_REGISTRY)


def evaluate_signal(name, bars, settings=None, *, allow_experimental=False):
    """Evaluate one registered signal and return one vote per input bar."""
    canonical = _signal_name(name, allow_experimental=allow_experimental)
    if settings is not None and not isinstance(settings, Mapping):
        raise TypeError("Signal settings must be a mapping.")
    fn = SIGNAL_REGISTRY.get(canonical) or EXPERIMENTAL_SIGNAL_REGISTRY[canonical]
    return fn(bars, settings)


STRATEGY_REGISTRY = {
    "RSI+EMA+VWAP": {
        "components": ["rsi", "ema_cross", "vwap"],
        "agreement": "weighted_vote", "threshold": 0.5,
    },
    "MACD+RSI": {
        "components": ["macd", "rsi"],
        "agreement": "all_agree", "threshold": 1.0,
    },
    "ORB+VWAP": {
        "components": ["orb", "vwap"],
        "agreement": "all_agree", "threshold": 1.0,
    },
    "RSI+ADX": {
        "components": ["rsi", "adx"],
        "agreement": "all_agree", "threshold": 1.0,
        "regime_filter": {"component": "adx", "allow": ["trend"]},
    },
    "EMA+MACD+ADX": {
        "components": ["ema_cross", "macd", "adx"],
        "agreement": "all_agree", "threshold": 1.0,
        "regime_filter": {"component": "adx", "allow": ["trend"]},
    },
    "SUPERTREND+ADX": {
        "components": ["supertrend", "adx"],
        "agreement": "all_agree", "threshold": 1.0,
        "regime_filter": {"component": "adx", "allow": ["trend"]},
    },
    "PULLBACK+VWAP": {
        "components": ["ema_pullback", "vwap"],
        "agreement": "all_agree", "threshold": 1.0,
    },
    "NR7+ADX": {
        "components": ["nr7_breakout", "adx"],
        "agreement": "all_agree", "threshold": 1.0,
        "regime_filter": {"component": "adx", "allow": ["trend"]},
    },
    "RS+EMA": {
        "components": ["rs_leader", "ema_cross"],
        "agreement": "all_agree", "threshold": 1.0,
    },
}


def list_strategies():
    """Return detached descriptions of the built-in combined strategies."""
    return [{"name": name, **deepcopy(spec)} for name, spec in STRATEGY_REGISTRY.items()]


def _registered_strategy_name(name):
    compact = name.upper().replace(" ", "").replace("_CROSS", "")
    for registered in STRATEGY_REGISTRY:
        if registered.replace(" ", "") == compact:
            return registered
    return None


def _resolve_strategy_spec(name_or_spec):
    if isinstance(name_or_spec, str):
        registered = _registered_strategy_name(name_or_spec)
        if registered:
            return registered, deepcopy(STRATEGY_REGISTRY[registered])
        if "+" not in name_or_spec:
            raise ValueError(f"Unknown strategy '{name_or_spec}'.")
        components = [_signal_name(part) for part in name_or_spec.split("+")]
        return name_or_spec, {"components": components, "agreement": "weighted_vote", "threshold": 0.5}
    if not isinstance(name_or_spec, Mapping):
        raise TypeError("Strategy must be a registered name or a mapping specification.")
    supplied = deepcopy(dict(name_or_spec))
    name = supplied.pop("name", "custom")
    registered = _registered_strategy_name(name) if isinstance(name, str) else None
    spec = deepcopy(STRATEGY_REGISTRY[registered]) if registered else {}
    spec.update(supplied)
    return registered or str(name), spec


def _component_specs(spec):
    raw_components = spec.get("components", spec.get("signals"))
    if not isinstance(raw_components, Sequence) or isinstance(raw_components, (str, bytes)) or not raw_components:
        raise ValueError("Strategy components must be a non-empty sequence.")
    global_settings = spec.get("settings", {})
    if not isinstance(global_settings, Mapping):
        raise TypeError("Strategy settings must be a mapping by component name.")
    global_settings = {_signal_name(name): settings for name, settings in global_settings.items()}
    raw_weights = spec.get("weights", {})
    if not isinstance(raw_weights, (Mapping, Sequence)) or isinstance(raw_weights, (str, bytes)):
        raise TypeError("Strategy weights must be a mapping or sequence.")
    if isinstance(raw_weights, Mapping):
        raw_weights = {_signal_name(name): weight for name, weight in raw_weights.items()}
    components = []
    seen = set()
    for index, item in enumerate(raw_components):
        if isinstance(item, str):
            name, local_settings, local_weight = _signal_name(item), None, None
        elif isinstance(item, Mapping):
            name = _signal_name(item.get("name"))
            local_settings = item.get("settings")
            local_weight = item.get("weight")
        else:
            raise TypeError("Each strategy component must be a name or mapping.")
        if name in seen:
            raise ValueError(f"Strategy component '{name}' is duplicated.")
        seen.add(name)
        settings = local_settings if local_settings is not None else global_settings.get(name, {})
        if not isinstance(settings, Mapping):
            raise TypeError(f"Settings for '{name}' must be a mapping.")
        if local_weight is not None:
            weight = local_weight
        elif isinstance(raw_weights, Mapping):
            weight = raw_weights.get(name, 1)
        else:
            weight = raw_weights[index] if index < len(raw_weights) else 1
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight) or weight <= 0:
            raise ValueError(f"Weight for '{name}' must be a positive finite number.")
        components.append({"name": name, "settings": dict(settings), "weight": float(weight)})
    return components


def evaluate_strategy(name_or_spec, bars):
    """Evaluate a named/spec strategy at the latest bar using deterministic votes."""
    strategy_name, spec = _resolve_strategy_spec(name_or_spec)
    components = _component_specs(spec)
    agreement = spec.get("agreement", spec.get("mode", spec.get("method", "weighted_vote")))
    if agreement not in ("all_agree", "weighted_vote"):
        raise ValueError("agreement must be 'all_agree' or 'weighted_vote'.")
    threshold = spec.get("agreement_threshold", spec.get("threshold", 1.0 if agreement == "all_agree" else 0.5))
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold):
        raise ValueError("Strategy threshold must be a finite number.")
    threshold = float(threshold)
    if not 0 < threshold <= 1:
        raise ValueError("Strategy threshold must be in (0, 1].")

    normalized = _normalize_signal_bars(bars)
    votes = {}
    for component in components:
        series = SIGNAL_REGISTRY[component["name"]](normalized, component["settings"])
        vote = series[-1] if series else _point(0, 0, "No bars were provided.", ready=False)
        votes[component["name"]] = {**vote, "weight": component["weight"]}

    ready = bool(normalized) and all(vote["ready"] for vote in votes.values())
    total_weight = sum(vote["weight"] for vote in votes.values())
    score = sum(vote["weight"] * vote["signal"] for vote in votes.values()) / total_weight if ready else 0.0
    regime = votes.get("adx", {}).get("regime", "unknown")
    reasons = [f"{name}: {vote['reason']}" for name, vote in votes.items()]

    filter_spec = spec.get("regime_filter")
    blocked = False
    if filter_spec:
        if filter_spec is True:
            filter_spec = {"component": "adx", "allow": ["trend"]}
        if not isinstance(filter_spec, Mapping):
            raise TypeError("regime_filter must be a mapping or true.")
        component_name = _signal_name(filter_spec.get("component", "adx"))
        allowed = filter_spec.get("allow", ["trend"])
        if isinstance(allowed, str):
            allowed = [allowed]
        if not isinstance(allowed, Sequence) or not allowed:
            raise TypeError("regime_filter allow must be a non-empty sequence.")
        if component_name not in votes:
            raise ValueError("The regime filter component must also be a strategy component.")
        component_regime = votes[component_name].get("regime", "unknown")
        if component_regime not in allowed:
            blocked = True
            reasons.append(f"Regime filter blocked the strategy: {component_regime} is not in {list(allowed)}.")

    signal = 0
    if ready and not blocked:
        component_votes = [vote["signal"] for vote in votes.values()]
        if agreement == "all_agree":
            if component_votes and all(vote == component_votes[0] and vote != 0 for vote in component_votes):
                signal = component_votes[0]
            else:
                reasons.append("All-agree mode found a neutral or conflicting component.")
        elif abs(score) >= threshold:
            signal = 1 if score > 0 else -1
        else:
            reasons.append(f"Weighted score {score:.3f} did not reach threshold {threshold:.3f}.")
    elif not ready:
        reasons.append("Strategy is warming up because at least one component is not ready.")

    aligned = [vote for vote in votes.values() if signal and vote["signal"] == signal]
    confidence = (
        sum(vote["confidence"] * vote["weight"] for vote in aligned) / sum(vote["weight"] for vote in aligned)
        if aligned else 0.0
    )
    return {
        "strategy": strategy_name,
        "signal": signal,
        "score": score,
        "confidence": confidence,
        "ready": ready,
        "agreement": agreement,
        "threshold": threshold,
        "regime": regime,
        "bar_count": len(normalized),
        "votes": votes,
        "reasons": reasons,
    }


def configured_series(item, candles, closes, interval):
    kind, name, key = item["type"], item["name"], item["id"]
    length = item["settings"].get("window")
    base = {"id": key, "type": kind, "name": name}
    if kind == "vwap":
        return [{**base, "points": list(session_vwap(candles, interval))}]
    if kind == "macd":
        line, signal, histogram = macd_values(closes)
        return [
            {**base, "id": f"{key}-{part}", "name": f"{name} · {part}", "component": part, "values": data}
            for part, data in (("MACD", line), ("Signal", signal), ("Histogram", histogram))
        ]
    if kind == "ema":
        data = ema(closes, length)
    elif kind == "rsi":
        data = rsi(closes, length)
    else:
        data = values(candles, kind, length)
    return [{**base, "values": data}]


BUILT_IN = {
    "ema": {"id": "ema", "name": "EMA (20)", "type": "ema", "settings": {"window": 20}},
    "rsi": {"id": "rsi", "name": "RSI (14)", "type": "rsi", "settings": {"window": 14}},
    "macd": {"id": "macd", "name": "MACD (12/26/9)", "type": "macd", "settings": {}},
    "vwap": {"id": "vwap", "name": "Session VWAP", "type": "vwap", "settings": {}},
}


def calculate_indicators(request, configured=()):
    pair = SmaPair(request.short, request.long)
    candles = sorted(request.candles, key=lambda item: item.timestamp)
    if len({item.timestamp for item in candles}) != len(candles):
        raise ValueError("Candle times must be unique.")
    short, long, crossovers = [], [], []
    for candle in candles:
        a, b, direction = pair.add(candle.close) if candle.ended else (None, None, None)
        short.append(a)
        long.append(b)
        if direction:
            crossovers.append({"timestamp": candle.timestamp, "direction": direction})
    closes = [candle.close if candle.ended else None for candle in candles]
    series = [
        {"id": "short", "type": "sma", "name": f"Short SMA ({request.short})", "values": short},
        {"id": "long", "type": "sma", "name": f"Long SMA ({request.long})", "values": long},
    ]
    items = [BUILT_IN[kind] for kind in dict.fromkeys(request.include)] if request.include is not None else configured
    for item in items:
        series.extend(configured_series(item, candles, closes, request.interval))
    for item in series:
        if "points" in item:
            continue
        item["points"] = [
            {"timestamp": candle.timestamp, "value": float(value) if value is not None else None}
            for candle, value in zip(candles, item.pop("values"), strict=True)
        ]
    return {"series": series, "crossovers": crossovers, "completed": sum(candle.ended for candle in candles)}


def configurations(db_path):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chart_indicators'"
        ).fetchone()
        if not exists:
            return []
        return [
            {"id": row_id, "name": name, "type": kind,
             "settings": {"window": window} if TYPES[kind][2] is not None else {}}
            for row_id, name, kind, window in connection.execute(
                "SELECT id, name, type, window FROM chart_indicators ORDER BY id"
            )
        ]


def _prepare_configurations(connection, window):
    if window > 2**63 - 1:
        raise ValueError("The window is too large to save.")
    connection.execute("BEGIN IMMEDIATE")


def save_configuration(db_path, config):
    if config.type not in TYPES:
        raise ValueError("Choose an available indicator type.")
    default = TYPES[config.type][2]
    window = getattr(config.settings, "window", None)
    if default is None and window is not None:
        raise ValueError("This indicator uses fixed settings.")
    # The original schema requires a positive window even for fixed settings.
    stored_window = window or default or 1
    with closing(sqlite3.connect(db_path, timeout=30.0)) as connection, connection:   # G13: writer timeout
        _prepare_configurations(connection, stored_window)
        try:
            connection.execute(
                "INSERT INTO chart_indicators (name, type, window) VALUES (?, ?, ?)",
                (config.name, config.type, stored_window),
            )
        except sqlite3.IntegrityError as error:
            raise ValueError("An indicator already uses that name.") from error
    return configurations(db_path)


def update_indicator_window(db_path, indicator_id, settings):
    with closing(sqlite3.connect(db_path, timeout=30.0)) as connection, connection:   # G13: writer timeout
        _prepare_configurations(connection, settings.window)
        row = connection.execute("SELECT type FROM chart_indicators WHERE id = ?", (indicator_id,)).fetchone()
        if row is None:
            raise LookupError("Saved indicator not found.")
        if TYPES[row[0]][2] is None:
            raise ValueError("This indicator uses fixed settings.")
        connection.execute(
            "UPDATE chart_indicators SET window = ? WHERE id = ?", (settings.window, indicator_id),
        )
    return configurations(db_path)
