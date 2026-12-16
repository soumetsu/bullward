import asyncio
import struct
import unittest
from datetime import UTC, datetime, timedelta
from io import BytesIO

from PIL import Image

from backend import chart_render
from backend.chart_capture import MAX_DATA_URL, PNG_SIGNATURE, decode_capture
from backend.chart_render import (
    DOWN_COLOR, MAX_CANDLES, UP_COLOR, _Layout, _clean, png_data_url, render_chart_png, render_snapshot_capture,
    render_snapshot_capture_async, render_snapshot_png, rendered_evidence,
)

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)


def stamp(index, start=datetime(2026, 12, 14, 14, 30, tzinfo=UTC)):
    return (start + timedelta(minutes=5 * index)).strftime("%Y-%m-%dT%H:%M:%SZ")


def rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def series(name, values):
    return {"id": name, "type": "sma", "name": name,
            "points": [{"timestamp": stamp(i), "value": v} for i, v in enumerate(values)]}


FIXTURE = [  # up, down, up with volume
    {"timestamp": stamp(0), "open": 100, "high": 106, "low": 99, "close": 105, "volume": 1000},
    {"timestamp": stamp(1), "open": 105, "high": 106, "low": 100, "close": 101, "volume": 3000},
    {"timestamp": stamp(2), "open": 101, "high": 109, "low": 100, "close": 108, "volume": 2000},
]


def image(png):
    return Image.open(BytesIO(png)).convert("RGB")


def snapshot(crossover="up"):
    closes = [10, 10, 10, 10, 11]
    short = [None, 9.8, 9.9, 9.9, 10.4]
    long = [None, 10.0, 10.0, 10.0, 10.1]
    candles = [{"timestamp": stamp(i), "open": c - 0.2, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": 10}
               for i, c in enumerate(closes)]
    return {"id": "snap-1", "candles": candles,
            "indicators": {"series": [series("short", short), series("long", long)],
                           "crossovers": [{"timestamp": stamp(4), "direction": "up"}]},
            "facts": {"symbol": "SPY", "interval": "5m", "candle_timestamp": stamp(4), "close": 11,
                      "sma": {"crossover": crossover}}}


class RenderTests(unittest.TestCase):
    def test_png_header_size_and_determinism(self):
        png = render_chart_png(FIXTURE, size=(640, 360))
        self.assertTrue(png.startswith(PNG_SIGNATURE))
        width, height = struct.unpack(">II", png[16:24])
        self.assertEqual((width, height), (640, 360))
        self.assertEqual(png, render_chart_png(list(FIXTURE), size=(640, 360)))
        self.assertNotEqual(png, render_chart_png(FIXTURE, size=(640, 360), theme="light"))

    def test_body_pixels_use_up_and_down_colors(self):
        size = (640, 360)
        png = render_chart_png(FIXTURE, size=size)
        pixels = image(png)
        layout = _Layout(_clean(FIXTURE), [], size)
        for index, color in ((0, UP_COLOR), (1, DOWN_COLOR), (2, UP_COLOR)):
            row = FIXTURE[index]
            y = layout.y((row["open"] + row["close"]) / 2)
            self.assertEqual(pixels.getpixel((layout.x(index), y)), rgb(color), index)
        # Wick above the down candle's body is drawn, background beside it is not.
        x, wick_y = layout.x(1), layout.y(105.8)
        self.assertEqual(pixels.getpixel((x, wick_y)), rgb(DOWN_COLOR))
        self.assertNotEqual(pixels.getpixel((x + layout.body // 2 + 3, wick_y)), rgb(DOWN_COLOR))
        # Volume bar of the tallest volume reaches the top of the volume pane.
        self.assertNotEqual(pixels.getpixel((layout.x(1), layout.volume_top + 2)), (0, 0, 0))

    def test_light_theme_background_and_overlay_line(self):
        size = (640, 360)
        line = {"id": "short", "type": "sma", "name": "Short SMA (2)",
                "points": [{"timestamp": stamp(i), "value": 103.0} for i in range(3)]}
        pixels = image(render_chart_png(FIXTURE, indicators=[line], size=size, theme="light"))
        self.assertEqual(pixels.getpixel((size[0] - 40, 5)), (255, 255, 255))
        layout = _Layout(_clean(FIXTURE), [[103.0] * 3], size)
        midpoint = (layout.x(0) + layout.x(1)) // 2 + layout.body // 2 + 1
        column = {pixels.getpixel((midpoint, y)) for y in range(layout.y(103.0) - 1, layout.y(103.0) + 2)}
        self.assertIn(rgb(chart_render.indicator_color(line)), column)

    def test_empty_nan_flat_and_garbage_inputs(self):
        for candles in ([], None, [{"timestamp": stamp(0), "open": float("nan"), "high": 1, "low": 1, "close": 1}],
                        [{"timestamp": "bad", "open": "x"}], ["not a dict"]):
            png = render_chart_png(candles, indicators={"series": [], "crossovers": []})
            self.assertTrue(png.startswith(PNG_SIGNATURE))
        flat = [{"timestamp": stamp(i), "open": 50, "high": 50, "low": 50, "close": 50, "volume": None}
                for i in range(5)]
        nan_line = series("short", [float("nan"), None, "x", 50.0, float("inf")])
        self.assertTrue(render_chart_png(flat, indicators=[nan_line]).startswith(PNG_SIGNATURE))
        self.assertEqual(len(_clean(FIXTURE + [{"open": float("inf"), "high": 1, "low": 1, "close": 1}])), 3)

    def test_size_and_candle_caps(self):
        png = render_chart_png(FIXTURE, size=(10_000, 10_000))
        self.assertEqual(struct.unpack(">II", png[16:24]), (2048, 1536))
        many = [{"timestamp": stamp(i), "open": 10 + i % 7, "high": 12 + i % 7, "low": 9 + i % 7,
                 "close": 11 + i % 5, "volume": i} for i in range(5000)]
        self.assertEqual(len(chart_render._window(_clean(many), None)), MAX_CANDLES)
        window = chart_render._window(_clean(many), stamp(100))
        self.assertIn(stamp(100), [row["timestamp"] for row in window])
        self.assertLessEqual(len(window), MAX_CANDLES)
        self.assertTrue(render_chart_png(many).startswith(PNG_SIGNATURE))

    def test_data_url_limit(self):
        url = png_data_url(render_chart_png(FIXTURE))
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertLessEqual(len(url), MAX_DATA_URL)
        with self.assertRaises(ValueError):
            png_data_url(b"\0" * MAX_DATA_URL)

    def test_snapshot_capture_passes_decode_capture_with_tag(self):
        snap = snapshot()
        url = render_snapshot_capture(snap)
        png, tag = decode_capture(url)
        self.assertEqual(tag, "snap-1")
        self.assertEqual(png, render_snapshot_png(snap))
        with self.assertRaises(ValueError):
            render_snapshot_capture({**snap, "candles": []})

    @_mark("thread")
    def test_snapshot_capture_async_matches_sync(self):
        snap = snapshot()
        url = render_snapshot_capture(snap)
        self.assertEqual(asyncio.run(asyncio.wait_for(render_snapshot_capture_async(snap), 5.0)), url)

    def test_rendered_evidence_matches_or_refuses(self):
        self.assertEqual(rendered_evidence(snapshot()),
                         {"readable": True, "crossover": "up", "matches_facts": True, "reason": ""})
        self.assertFalse(rendered_evidence(snapshot("down"))["matches_facts"])
        hidden = snapshot()
        hidden["facts"] = {**hidden["facts"], "candle_timestamp": stamp(99)}
        self.assertFalse(rendered_evidence(hidden)["readable"])
        no_long = snapshot()
        no_long["indicators"] = {"series": no_long["indicators"]["series"][:1], "crossovers": []}
        self.assertFalse(rendered_evidence(no_long)["readable"])

    def test_pixels_decode_within_capture_limits(self):
        png = render_chart_png(FIXTURE, size=(1280, 720), snapshot_id="x")
        self.assertEqual(decode_capture(png_data_url(png))[1], "x")


if __name__ == "__main__":
    unittest.main()
