"""Completed-candle indicator registry and saved configurations."""

from collections import deque
from contextlib import closing
from datetime import datetime, timedelta
from fractions import Fraction
import sqlite3
from typing import Annotated, Literal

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
    with closing(sqlite3.connect(db_path)) as connection, connection:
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
    with closing(sqlite3.connect(db_path)) as connection, connection:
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
