import asyncio
from decimal import Decimal
from types import SimpleNamespace
import threading
from threading import Event, current_thread
import time
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from backend.webull_stream import WebullSDKStreamTransport, WebullStreamError, make_transport
from backend.webull_token import load_verified_sdk_token, save_verified_sdk_token

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)


NOW = time.time_ns() // 1_000_000


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.on_connect_success = None
        self.on_quotes_message = None
        self.on_disconnect = None
        self.started = Event()
        self.stopped = Event()
        self.subscriptions = []
        self.unsubscriptions = []
        self.worker_name = None
        self.api_client = SimpleNamespace(set_token=lambda token: setattr(self, "access_token", token))
        self._init_client = lambda: (_ for _ in ()).throw(AssertionError("vendor token initialization ran"))

    def connect_and_loop_forever(self, logger_enable=True):
        self.worker_name = current_thread().name
        self.started.set()
        self.on_connect_success(self, object(), self.args[3])
        self.stopped.wait(2)

    def subscribe(self, symbols, category, sub_types):
        self.subscriptions.append((symbols, category, sub_types))

    def unsubscribe(self, symbols, category, sub_types):
        self.unsubscriptions.append((symbols, category, sub_types))

    def disconnect(self):
        self.stopped.set()

    def emit(self, topic, payload):
        self.on_quotes_message(self, topic, payload)


class FailingClient(FakeClient):
    def connect_and_loop_forever(self, logger_enable=True):
        self.started.set()
        raise RuntimeError("secret-bearing vendor exception")


def payload(symbol="AAPL", timestamp=NOW, **fields):
    return SimpleNamespace(basic=SimpleNamespace(symbol=symbol, timestamp=timestamp), **fields)


@_mark("thread")
class WebullStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clients = []

        def factory(*args, **kwargs):
            client = FakeClient(*args, **kwargs)
            self.clients.append(client)
            return client

        self.transport = WebullSDKStreamTransport(
            "key",
            "secret",
            client_factory=factory,
            category="US_STOCK",
            sub_types=("QUOTE", "SNAPSHOT", "TICK"),
            connect_timeout=1,
        )

    async def asyncTearDown(self):
        for client in self.clients:
            client.stopped.set()
        await self.transport.disconnect()
        # Wait briefly for any short-lived webull-sdk-control thread to exit cleanly.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            lingering = [t for t in threading.enumerate() if t.name.startswith("webull-sdk-") and t.is_alive()]
            if not lingering:
                break
            await asyncio.sleep(0.01)

    async def test_connect_subscribe_and_clean_disconnect(self):
        await self.transport.connect()
        client = self.clients[0]
        self.assertEqual(client.worker_name, "webull-sdk-stream")
        self.assertEqual(client.kwargs["mqtt_port"], 1883)
        self.assertEqual(client.kwargs["transport"], "tcp")
        self.assertTrue(self.transport.worker_alive)
        await self.transport.subscribe(("aapl", "SPY", "AAPL"))
        self.assertEqual(
            client.subscriptions,
            [(["AAPL", "SPY"], "US_STOCK", ["QUOTE", "SNAPSHOT", "TICK"])],
        )
        await self.transport.unsubscribe(("AAPL",))
        self.assertEqual(client.unsubscriptions[0][0], ["AAPL"])
        await self.transport.disconnect()
        self.assertFalse(self.transport.worker_alive)

    async def test_merges_sdk_objects_and_preserves_level_one_fields(self):
        await self.transport.connect()
        client = self.clients[0]
        client.emit(
            "quote",
            payload(
                asks=[SimpleNamespace(price=Decimal("251.12"), size=300)],
                bids=[SimpleNamespace(price=Decimal("251.10"), size=200)],
            ),
        )
        with self.assertRaises(TimeoutError):
            await self.transport.receive(0.01)
        client.emit("snapshot", payload(price=Decimal("251.11"), last_trade_time=NOW + 5, volume=123456))
        message = await self.transport.receive(1)
        self.assertEqual(
            {key: message[key] for key in (
                "symbol", "bid", "ask", "bid_size", "ask_size", "last",
                "quote_time_ms", "day_volume",
            )},
            {
                "symbol": "AAPL", "bid": 251.10, "ask": 251.12,
                "bid_size": 200, "ask_size": 300, "last": 251.11,
                "quote_time_ms": NOW, "day_volume": 123456,
            },
        )
        self.assertGreaterEqual(message["recv_ts_ms"], NOW)
        self.assertEqual(message["price"], message["last"])
        self.assertEqual(message["time"], NOW + 5)

    async def test_tick_updates_last_without_losing_quote_or_day_volume(self):
        await self.transport.connect()
        client = self.clients[0]
        client.emit("quote", payload(asks=[{"price": "20.02", "size": "8"}],
                                     bids=[{"price": "20.01", "size": "7"}]))
        client.emit("snapshot", payload(price="20.015", last_trade_time=NOW, volume="900"))
        await self.transport.receive(1)
        client.emit("tick", payload(price="20.02", time=NOW + 10, volume="2"))
        message = await self.transport.receive(1)
        self.assertEqual(message["last"], 20.02)
        self.assertEqual(message["day_volume"], 900)
        self.assertEqual(message["bid_size"], 7)
        self.assertEqual(message["quote_time_ms"], NOW)
        self.assertEqual(message["time"], NOW + 10)

    async def test_receive_timeout_and_disconnected_receive(self):
        with self.assertRaisesRegex(WebullStreamError, "not connected"):
            await self.transport.receive(0.01)
        await self.transport.connect()
        with self.assertRaises(TimeoutError):
            await self.transport.receive(0.01)

    async def test_connection_failure_is_sanitized_and_thread_stops(self):
        failing = WebullSDKStreamTransport(
            "key", "secret", client_factory=FailingClient, connect_timeout=1,
        )
        try:
            with self.assertRaisesRegex(WebullStreamError, "connection failed") as raised:
                await failing.connect()
            self.assertNotIn("secret-bearing", str(raised.exception))
            self.assertFalse(failing.worker_alive)
        finally:
            await failing.disconnect()

    async def test_unexpected_disconnect_signals_receive(self):
        await self.transport.connect()
        self.clients[0].on_disconnect(self.clients[0], None, 7)
        with self.assertRaisesRegex(WebullStreamError, "disconnected"):
            await self.transport.receive(1)

    async def test_rejects_invalid_symbols_without_sdk_call(self):
        await self.transport.connect()
        with self.assertRaises(ValueError):
            await self.transport.subscribe(("AAPL;DROP",))
        self.assertEqual(self.clients[0].subscriptions, [])


class FactoryTests(unittest.TestCase):
    def test_returns_none_when_unconfigured(self):
        with patch("backend.webull_stream.setting", return_value=""), patch(
            "backend.webull_stream._load_sdk"
        ) as loader:
            self.assertIsNone(make_transport())
        loader.assert_not_called()

    def test_returns_none_when_sdk_is_unavailable(self):
        values = {"WEBULL_API_KEY": "key", "WEBULL_API_SECRET": "secret"}
        with patch("backend.webull_stream.setting", side_effect=values.get), patch(
            "backend.webull_stream.load_verified_sdk_token", return_value="verified"), patch(
            "backend.webull_stream._load_sdk", side_effect=ImportError
        ):
            self.assertIsNone(make_transport())

    def test_factory_uses_production_sdk_configuration(self):
        values = {"WEBULL_API_KEY": "key", "WEBULL_API_SECRET": "secret"}
        components = (FakeClient, "US_STOCK", ("QUOTE", "SNAPSHOT", "TICK"), "us", object())
        with patch("backend.webull_stream.setting", side_effect=values.get), patch(
            "backend.webull_stream.load_verified_sdk_token", return_value="verified"), patch(
            "backend.webull_stream._load_sdk", return_value=components
        ):
            transport = make_transport()
        self.assertIsInstance(transport, WebullSDKStreamTransport)

    def test_factory_refuses_to_load_sdk_without_explicitly_verified_token(self):
        values = {"WEBULL_API_KEY": "key", "WEBULL_API_SECRET": "secret"}
        with patch("backend.webull_stream.setting", side_effect=values.get), patch(
            "backend.webull_stream.load_verified_sdk_token", return_value=None), patch(
            "backend.webull_stream._load_sdk") as loader:
            with self.assertRaisesRegex(WebullStreamError, "scripts.verify_webull"):
                make_transport()
        loader.assert_not_called()

    def test_verified_token_file_round_trip_and_rejects_pending(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "token.txt"
            save_verified_sdk_token("fixture-token", 1999999999, path)
            self.assertEqual(load_verified_sdk_token(path), "fixture-token")
            path.write_text("fixture-token\n1999999999\nPENDING\n", encoding="utf-8")
            self.assertIsNone(load_verified_sdk_token(path))

    def test_check_webull_stream_and_feed_compare_refuse_sdk_without_verified_token(self):
        from backend import feed_compare
        from scripts import check_webull_stream
        values = {"WEBULL_API_KEY": "key", "WEBULL_API_SECRET": "secret"}
        with patch("backend.webull_stream.setting", side_effect=values.get), patch(
            "backend.settings.setting", side_effect=values.get), patch(
            "backend.webull_stream.load_verified_sdk_token", return_value=None), patch(
            "backend.webull_stream._load_sdk") as loader:
            result = asyncio.run(check_webull_stream.check(1.0))
            self.assertEqual(result["status"], "rejected")
            self.assertIn("scripts.verify_webull", result["reason"])
            stream_source = next(s for s in feed_compare.default_sources() if s.name == "webull_stream")
            compared = asyncio.run(feed_compare.compare_feeds(("AAPL",), 1.0, sources=[stream_source],
                                                              clock=lambda: 1_000_000))
            self.assertEqual(compared["sources"]["webull_stream"]["status"], feed_compare.NOT_AVAILABLE)
            self.assertIn("scripts.verify_webull", compared["sources"]["webull_stream"]["detail"])
        loader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
