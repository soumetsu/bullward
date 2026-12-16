import asyncio
import ssl
import unittest
from unittest import mock

from backend import schwab_callback

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)


class FakeClient:
    def __init__(self, fail=False):
        self.urls, self.fail = [], fail

    async def authorize(self, url):
        self.urls.append(url)
        if self.fail:
            raise RuntimeError("Login state did not match. Start the Schwab login again.")
        return {"state": "ok"}


async def fetch(port, target):
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context)
    try:
        writer.write(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), 5)
        return data.decode()
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception:
            pass


def free_port():
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        schwab_callback._task = None

    async def asyncTearDown(self):
        task = schwab_callback._task
        schwab_callback._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
            except TimeoutError:
                pass

    @_mark("loopback")
    @_mark("thread")
    async def test_redirect_is_exchanged_once_and_listener_closes(self):
        port, client = free_port(), FakeClient()
        self.assertTrue(schwab_callback.start(client, f"https://127.0.0.1:{port}", timeout=10))
        self.assertFalse(schwab_callback.start(client, f"https://127.0.0.1:{port}", timeout=10))
        page = ""
        for _ in range(50):  # wait for the certificate and bind
            try:
                page = await fetch(port, "/?code=abc%40&session=s&state=x")
                break
            except OSError:
                await asyncio.sleep(0.2)
        self.assertIn("Schwab connected", page)
        self.assertEqual(client.urls, [f"https://127.0.0.1:{port}/?code=abc%40&session=s&state=x"])
        await asyncio.wait_for(schwab_callback._task, 5)
        with self.assertRaises(OSError):
            await fetch(port, "/")

    @_mark("loopback")
    @_mark("thread")
    async def test_failure_is_shown_without_secrets_and_ignores_unrelated_requests(self):
        port, client = free_port(), FakeClient(fail=True)
        schwab_callback.start(client, f"https://127.0.0.1:{port}", timeout=2)
        idle = ""
        for _ in range(50):
            try:
                idle = await fetch(port, "/favicon.ico")
                break
            except OSError:
                await asyncio.sleep(0.2)
        self.assertIn("Waiting for Schwab", idle)
        self.assertEqual(client.urls, [])
        page = await fetch(port, "/?code=zzz&state=bad")
        self.assertIn("Schwab login failed", page)
        self.assertNotIn("zzz", page)
        await asyncio.wait_for(schwab_callback._task, 6)

    async def test_non_loopback_callback_is_not_started(self):
        self.assertFalse(schwab_callback.start(FakeClient(), "https://example.com:8182"))


if __name__ == "__main__":
    unittest.main()
