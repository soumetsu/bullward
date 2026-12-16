"""Server-side chart renderer (Tier 2 only): frozen snapshot -> tagged PNG for the AI analyst.

Replaces the browser capture (FrozenChartCapture.vue + chartCapture.tagCapture) so the backend engine can
attach chart evidence without a tab. Pillow only, deterministic (same input and Pillow build -> same bytes),
bounded (at most MAX_CANDLES bars and MAX_SIZE pixels). Rendering is CPU work of tens of milliseconds: call it
via asyncio.to_thread (render_snapshot_capture_async) and never from the Tier 1 loop.

Contract kept with backend.chart_capture.decode_capture and decisions.request_decision:
RGB 8-bit PNG within 2048x1536, one tEXt chunk "invest-snapshot\\0<snapshot id>", data URL within MAX_DATA_URL.
The visual-match gate (decisions._review_result) compares the model's crossover reading against the Python
crossover; rendered_evidence() reports what this renderer actually draws at the selected candle so callers can
refuse to send an image whose drawn evidence cannot support that reading (the gate itself is unchanged).
"""

import asyncio
import math
from base64 import b64encode
from datetime import UTC, datetime
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo

from .chart_capture import DATA_PREFIX, MAX_DATA_URL, decode_capture

MAX_CANDLES = 300
MAX_SIZE = (2048, 1536)  # decode_capture's IHDR limits
MIN_SIZE = (320, 200)
DEFAULT_SIZE = (1280, 720)
TAG_KEY = "invest-snapshot"

UP_COLOR = "#148574"  # frontend/src/chartData.js
DOWN_COLOR = "#c85b4f"
THEMES = {  # CandleChart.vue applyTheme
    "dark": {"bg": "#000000", "text": "#b8b8b8", "grid": "#1c1c1c", "border": "#262626", "muted": "#6b6b6b"},
    "light": {"bg": "#ffffff", "text": "#66736e", "grid": "#eef2ef", "border": "#e3e9e5", "muted": "#9aa6a1"},
}
PRICE_OVERLAYS = ("sma", "ema", "vwap")  # oscillators (rsi, macd, range) are not drawn on the price pane
BUY_COLOR, SELL_COLOR = "#2f7de1", "#d9822b"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def indicator_color(item):
    """Mirror of chartData.indicatorColor so server and browser charts use the same legend colors."""
    if item.get("id") == "short":
        return "#385bbc"
    if item.get("id") == "long":
        return "#ad5920"
    kind = item.get("type")
    if kind == "ema":
        return "#8049a8"
    if kind == "vwap":
        return "#087f82"
    if kind == "rsi":
        return "#814261"
    return "#3561a2" if kind == "macd" else "#7052a8"


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _time(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    number = _number(value) if not isinstance(value, str) else None
    if number is not None:
        try:
            return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _clean(candles):
    """Finite OHLC rows only, high/low widened to contain open/close; volume None when unknown."""
    rows = []
    for raw in candles or ():
        if not isinstance(raw, dict):
            continue
        o, h, l, c = (_number(raw.get(key)) for key in ("open", "high", "low", "close"))
        if None in (o, h, l, c):
            continue
        volume = _number(raw.get("volume"))
        rows.append({"timestamp": raw.get("timestamp"), "time": _time(raw.get("timestamp")),
                     "open": o, "high": max(o, h, l, c), "low": min(o, h, l, c), "close": c,
                     "volume": volume if volume is not None and volume >= 0 else None})
    return rows


def _window(rows, selected):
    """At most MAX_CANDLES rows; keep the selected candle (plus a little context after it) in view."""
    if len(rows) <= MAX_CANDLES:
        return rows
    index = next((i for i, row in enumerate(rows) if selected is not None and row["timestamp"] == selected), None)
    end = len(rows) if index is None else min(len(rows), index + 1 + 20)
    return rows[max(0, end - MAX_CANDLES):end]


def _series(indicators):
    if isinstance(indicators, dict):
        return list(indicators.get("series") or ())
    return list(indicators or ())


def _nice_step(span, count):
    raw = span / max(count, 1)
    power = 10 ** math.floor(math.log10(raw))
    for factor in (1, 2, 2.5, 5, 10):
        if raw <= factor * power:
            return factor * power
    return 10 * power


def _price_text(value, step):
    decimals = max(0, min(6, -math.floor(math.log10(step)) + (1 if step < 1 else 0))) if step > 0 else 2
    decimals = max(decimals, 2) if abs(value) < 10000 else decimals
    return f"{value:,.{decimals}f}"


@lru_cache(maxsize=8)
def _font(size):
    return ImageFont.load_default(size=size)


def _hex(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def _blend(color, background, alpha):
    a, b = _hex(color), _hex(background)
    return tuple(round(x * alpha + y * (1 - alpha)) for x, y in zip(a, b))


class _Layout:
    """Pixel geometry shared by the renderer and tests."""

    def __init__(self, rows, series, size):
        self.width, self.height = size
        self.header = 30
        self.axis = 78  # right price axis
        self.footer = 26  # time axis
        self.left = 8
        plot_bottom = self.height - self.footer
        volume_h = max(30, round((plot_bottom - self.header) * 0.18)) if any(
            row["volume"] is not None for row in rows) else 0
        self.price_top, self.price_bottom = self.header + 6, plot_bottom - volume_h - (8 if volume_h else 0)
        self.volume_top, self.volume_bottom = plot_bottom - volume_h, plot_bottom
        self.plot_right = self.width - self.axis
        self.count = len(rows)
        self.spacing = (self.plot_right - self.left) / max(self.count, 1)
        body = max(1, int(self.spacing * 0.7))
        self.body = body if body % 2 or body == 1 else body - 1
        lows = [row["low"] for row in rows]
        highs = [row["high"] for row in rows]
        for item in series:
            lows.extend(item)
            highs.extend(item)
        low, high = (min(lows), max(highs)) if lows else (0.0, 1.0)
        pad = (high - low) * 0.06 or max(abs(high) * 0.01, 0.01)
        self.low, self.high = low - pad, high + pad
        volumes = [row["volume"] for row in rows if row["volume"] is not None]
        self.max_volume = max(volumes) if volumes and max(volumes) > 0 else 1.0

    def x(self, index):
        return round(self.left + self.spacing * (index + 0.5))

    def y(self, price):
        span = self.high - self.low
        return round(self.price_bottom - (price - self.low) / span * (self.price_bottom - self.price_top))

    def volume_y(self, volume):
        return round(self.volume_bottom - volume / self.max_volume * (self.volume_bottom - self.volume_top))


def _points(item, positions, count):
    """Series values aligned to window indices (None where missing/NaN)."""
    values = [None] * count
    points = item.get("points")
    if points is not None:
        for point in points:
            index = positions.get(point.get("timestamp")) if isinstance(point, dict) else None
            if index is not None:
                values[index] = _number(point.get("value"))
    else:  # plain list aligned to the input candles' tail
        raw = list(item.get("values") or ())[-count:]
        for offset, value in enumerate(raw):
            values[count - len(raw) + offset] = _number(value)
    return values


def _time_label(moment, previous, daily):
    if moment is None:
        return ""
    day = f"{_MONTHS[moment.month - 1]} {moment.day}"
    if daily:
        return f"{day} {moment.year}" if previous is None or previous.year != moment.year else day
    return day if previous is not None and previous.date() != moment.date() else moment.strftime("%H:%M")


def _header(symbol, interval, session, last):
    parts = [str(part)[:16] for part in (symbol, interval, session) if part] or ["Chart"]
    if last is not None:
        clock = "" if (last.hour, last.minute) == (0, 0) else f" {last:%H:%M}"
        parts.append(f"through {_MONTHS[last.month - 1]} {last.day} {last.year}{clock}")
    return "  ".join(parts + ["UTC"])


def render_chart_png(candles, *, indicators=None, markers=None, size=DEFAULT_SIZE, theme="dark",
                     symbol=None, interval=None, session=None, selected=None, snapshot_id=None):
    """Render candles to PNG bytes.

    candles: [{"timestamp", "open", "high", "low", "close", "volume"?}] in time order (snapshot["candles"]).
    indicators: snapshot["indicators"] ({"series": [...], "crossovers": [...]}) or a list of series
      ({"id", "type", "name", "points": [{"timestamp", "value"}]}); crossovers are drawn like the browser's
      "SMA up"/"SMA down" markers.
    markers: [{"timestamp", "side": "buy"|"sell", "text"?}] fill markers.
    selected: timestamp of the decision candle, drawn as a dashed vertical guide.
    snapshot_id: when given, embeds the tEXt "invest-snapshot" tag that decode_capture requires.
    """
    palette = THEMES.get(theme, THEMES["dark"])
    width = min(max(int(size[0]), MIN_SIZE[0]), MAX_SIZE[0])
    height = min(max(int(size[1]), MIN_SIZE[1]), MAX_SIZE[1])
    rows = _window(_clean(candles), selected)
    positions = {row["timestamp"]: index for index, row in enumerate(rows)}
    series = [item for item in _series(indicators) if isinstance(item, dict)]
    overlays = [item for item in series if item.get("type", "sma") in PRICE_OVERLAYS and not item.get("component")]
    overlay_values = [_points(item, positions, len(rows)) for item in overlays]
    layout = _Layout(rows, [[v for v in values if v is not None] for values in overlay_values], (width, height))

    image = Image.new("RGB", (width, height), palette["bg"])
    draw = ImageDraw.Draw(image)
    small, regular = _font(11), _font(13)

    # Price grid and axis.
    span = layout.high - layout.low
    step = _nice_step(span, max(3, (layout.price_bottom - layout.price_top) // 60))
    tick = math.ceil(layout.low / step) * step
    last_y = layout.y(rows[-1]["close"]) if rows else None
    while tick <= layout.high:
        y = layout.y(tick)
        draw.line([(layout.left, y), (layout.plot_right, y)], fill=palette["grid"])
        if last_y is None or abs(y - last_y) > 16:  # keep the last-price tag readable
            draw.text((layout.plot_right + 6, y), _price_text(tick, step), fill=palette["text"], font=small,
                      anchor="lm")
        tick += step
    draw.line([(layout.plot_right, layout.header), (layout.plot_right, layout.volume_bottom)], fill=palette["border"])
    draw.line([(layout.left, layout.volume_bottom), (layout.plot_right, layout.volume_bottom)],
              fill=palette["border"])

    # Time grid and axis: labels at least ~110 px apart, preferring day boundaries.
    if rows:
        every = max(1, math.ceil(110 / layout.spacing))
        times = [row["time"] for row in rows]
        daily = all(t is not None and (t.hour, t.minute) == (0, 0) for t in times)
        last_x = -10**9
        previous = labeled = None
        for index, moment in enumerate(times):
            boundary = moment is not None and previous is not None and moment.date() != previous.date() and not daily
            x = layout.x(index)
            if (index % every == 0 or boundary) and x - last_x >= 90 and x < layout.plot_right - 20:
                draw.line([(x, layout.header), (x, layout.volume_bottom)], fill=palette["grid"])
                label = _time_label(moment, labeled, daily)
                half_label = int(draw.textlength(label, font=small)) // 2
                draw.text((max(x, layout.left + half_label), layout.volume_bottom + 6), label,
                          fill=palette["text"], font=small, anchor="mt")
                last_x = x
                labeled = moment or labeled
            if moment is not None:
                previous = moment
        if layout.volume_bottom > layout.volume_top:
            draw.line([(layout.left, layout.volume_top - 4), (layout.plot_right, layout.volume_top - 4)],
                      fill=palette["border"])

    # Selected candle guide (behind the candles).
    selected_index = positions.get(selected) if selected is not None else None
    if selected_index is not None:
        x = layout.x(selected_index)
        for y in range(layout.header, layout.volume_bottom, 8):
            draw.line([(x, y), (x, min(y + 4, layout.volume_bottom))], fill=palette["muted"])

    # Volume, then candles.
    half = layout.body // 2
    for index, row in enumerate(rows):
        x = layout.x(index)
        color = UP_COLOR if row["close"] >= row["open"] else DOWN_COLOR
        if row["volume"] is not None and row["volume"] > 0:
            draw.rectangle([(x - half, layout.volume_y(row["volume"])), (x + half, layout.volume_bottom - 1)],
                           fill=_blend(color, palette["bg"], 0.45))
        draw.line([(x, layout.y(row["high"])), (x, layout.y(row["low"]))], fill=color)
        top, bottom = sorted((layout.y(row["open"]), layout.y(row["close"])))
        draw.rectangle([(x - half, top), (x + half, max(bottom, top + 1))], fill=color)

    # Indicator overlays.
    for item, values in zip(overlays, overlay_values):
        color = indicator_color(item)
        segment = []
        for index, value in enumerate(values + [None]):
            if value is None:
                if len(segment) > 1:
                    draw.line(segment, fill=color, width=2, joint="curve")
                segment = []
            else:
                segment.append((layout.x(index), layout.y(value)))

    # Crossover and fill markers.
    crossovers = indicators.get("crossovers") if isinstance(indicators, dict) else None
    drawn = [(item.get("timestamp"), item.get("direction")) for item in crossovers or () if isinstance(item, dict)]
    drawn += [(item.get("timestamp"), item.get("side")) for item in markers or () if isinstance(item, dict)]
    texts = {"up": "SMA up", "down": "SMA down", "buy": "Buy", "sell": "Sell"}
    colors = {"up": UP_COLOR, "down": DOWN_COLOR, "buy": BUY_COLOR, "sell": SELL_COLOR}
    custom = {(item.get("timestamp"), item.get("side")): item.get("text")
              for item in markers or () if isinstance(item, dict) and item.get("text")}
    stacked = {}
    for timestamp, kind in drawn:
        index = positions.get(timestamp)
        if index is None or kind not in texts:
            continue
        row = rows[index]
        x = layout.x(index)
        below = kind in ("up", "buy")
        level = stacked.get((index, below), 0)
        stacked[(index, below)] = level + 1
        offset = 8 + level * 26
        color = colors[kind]
        text = str(custom.get((timestamp, kind)) or texts[kind])[:24]
        if below:
            tip = min(layout.y(row["low"]) + offset, layout.price_bottom - 18)
            draw.polygon([(x, tip), (x - 6, tip + 9), (x + 6, tip + 9)], fill=color)
            draw.text((x, tip + 11), text, fill=color, font=small, anchor="mt")
        else:
            tip = max(layout.y(row["high"]) - offset, layout.price_top + 18)
            draw.polygon([(x, tip), (x - 6, tip - 9), (x + 6, tip - 9)], fill=color)
            draw.text((x, tip - 11), text, fill=color, font=small, anchor="mb")

    # Last price tag on the axis.
    if rows:
        last = rows[-1]
        color = UP_COLOR if last["close"] >= last["open"] else DOWN_COLOR
        y = layout.y(last["close"])
        draw.rectangle([(layout.plot_right + 1, y - 9), (width - 1, y + 9)], fill=color)
        draw.text((layout.plot_right + 6, y), _price_text(last["close"], step), fill="#ffffff", font=small, anchor="lm")

    # Header: symbol/interval/session and the legend in series colors.
    draw.rectangle([(0, 0), (width, layout.header - 1)], fill=palette["bg"])
    x = 10
    header = _header(symbol, interval, session, rows[-1]["time"] if rows else None)
    draw.text((x, layout.header // 2), header, fill=palette["text"], font=regular, anchor="lm")
    x += int(draw.textlength(header, font=regular)) + 18
    for item in overlays:
        name = str(item.get("name") or item.get("id") or "")[:32]
        if not name:
            continue
        color = indicator_color(item)
        draw.rectangle([(x, layout.header // 2 - 1), (x + 12, layout.header // 2 + 1)], fill=color)
        draw.text((x + 16, layout.header // 2), name, fill=color, font=small, anchor="lm")
        x += 16 + int(draw.textlength(name, font=small)) + 14
    if not rows:
        draw.text(((layout.left + layout.plot_right) // 2, (layout.price_top + layout.price_bottom) // 2),
                  "No completed candles", fill=palette["muted"], font=regular, anchor="mm")
    draw.line([(0, layout.header - 1), (width, layout.header - 1)], fill=palette["border"])

    info = PngInfo()
    if snapshot_id is not None:
        info.add_text(TAG_KEY, str(snapshot_id))
    output = BytesIO()
    image.save(output, format="PNG", pnginfo=info, compress_level=6, optimize=False)
    return output.getvalue()


def png_data_url(png):
    """Data URL in the browser capture's format; ValueError when it would exceed MAX_DATA_URL."""
    url = DATA_PREFIX + b64encode(png).decode("ascii")
    if len(url) > MAX_DATA_URL:
        raise ValueError("The rendered chart exceeds the capture size limit.")
    return url


def _snapshot_kwargs(snapshot):
    facts = snapshot.get("facts") or {}
    return {"symbol": facts.get("symbol"), "interval": facts.get("interval"),
            "session": facts.get("chart_session"), "selected": facts.get("candle_timestamp")}


def render_snapshot_png(snapshot, *, size=DEFAULT_SIZE, theme="dark"):
    """Tagged PNG for a frozen decision snapshot (decisions.create_snapshot output)."""
    return render_chart_png(snapshot.get("candles") or [], indicators=snapshot.get("indicators"),
                            size=size, theme=theme, snapshot_id=snapshot["id"], **_snapshot_kwargs(snapshot))


def render_snapshot_capture(snapshot, *, size=DEFAULT_SIZE, theme="dark"):
    """image_url for request_decision(..., image_url=...): same contract as the browser capture.

    Raises ValueError like FrozenChartCapture.take when there is no completed chart at the cutoff, and verifies
    the result with decode_capture so a server image can never be accepted on weaker terms than a browser one.
    """
    facts = snapshot.get("facts") or {}
    if not snapshot.get("candles") or facts.get("close") is None:
        raise ValueError("There is no completed chart at this cutoff.")
    url = png_data_url(render_snapshot_png(snapshot, size=size, theme=theme))
    _, tag = decode_capture(url)
    if tag != snapshot["id"]:
        raise ValueError("The rendered chart is not tagged with its snapshot.")
    return url


async def render_snapshot_capture_async(snapshot, *, size=DEFAULT_SIZE, theme="dark"):
    """Off-loop variant for async engines (Tier 2 only)."""
    return await asyncio.to_thread(render_snapshot_capture, snapshot, size=size, theme=theme)


def rendered_evidence(snapshot):
    """What the rendered image shows at the selected candle, from the drawn series and markers.

    The visual-match gate compares the model's crossover reading to facts["sma"]["crossover"]. A browser image
    proved readability by human-visible pixels; the server equivalent is this check, which uses the same
    window and points the renderer draws. Returns {"readable": bool, "crossover": "up"|"down"|"none"|None,
    "matches_facts": bool, "reason": str}. Callers should send the image only when readable and matches_facts;
    otherwise fall back to structured facts only (no image), never to a weaker gate.
    """
    facts = snapshot.get("facts") or {}
    selected = facts.get("candle_timestamp")
    rows = _window(_clean(snapshot.get("candles")), selected)
    positions = {row["timestamp"]: index for index, row in enumerate(rows)}
    index = positions.get(selected)
    expected = (facts.get("sma") or {}).get("crossover") or "none"
    if index is None:
        return {"readable": False, "crossover": None, "matches_facts": False,
                "reason": "The selected candle is outside the rendered window."}
    series = {item.get("id"): item for item in _series(snapshot.get("indicators")) if isinstance(item, dict)}
    if "short" not in series or "long" not in series:
        return {"readable": False, "crossover": None, "matches_facts": False,
                "reason": "Both SMA lines are required to read a crossover."}
    short = _points(series["short"], positions, len(rows))
    long = _points(series["long"], positions, len(rows))
    if index == 0 or None in (short[index], long[index], short[index - 1], long[index - 1]):
        return {"readable": False, "crossover": None, "matches_facts": False,
                "reason": "Both SMA lines must be drawn at and before the selected candle."}
    before, after = short[index - 1] - long[index - 1], short[index] - long[index]
    drawn = "up" if before <= 0 < after else "down" if before >= 0 > after else "none"
    crossovers = (snapshot.get("indicators") or {}).get("crossovers") if isinstance(
        snapshot.get("indicators"), dict) else None
    marker = next((item.get("direction") for item in crossovers or ()
                   if isinstance(item, dict) and item.get("timestamp") == selected), None) or "none"
    matches = drawn == expected and marker == expected
    return {"readable": True, "crossover": drawn, "matches_facts": matches,
            "reason": "" if matches else f"Drawn crossover {drawn} and marker {marker} disagree with {expected}."}
