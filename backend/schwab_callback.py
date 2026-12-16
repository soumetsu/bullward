"""One-shot local HTTPS listener that catches Schwab's OAuth redirect.

Schwab only redirects to the registered ``https://127.0.0.1:8182``. Without a listener the browser shows
"refused to connect" and the one-time code must be pasted back within about 30 seconds. This listener binds
loopback only, presents a throwaway self-signed certificate (the browser shows a one-time warning), accepts a
single redirect, exchanges the code immediately and then closes. The paste endpoint remains as a fallback.
"""

from __future__ import annotations

import asyncio
import html
import logging
import shutil
import ssl
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

LISTEN_SECONDS = 240
MAX_REQUEST_BYTES = 8192
DONE_URL = "http://127.0.0.1:5175/?source=technical"
_task: asyncio.Task | None = None


def _make_context(directory: Path) -> ssl.SSLContext:
    """Create a short-lived self-signed certificate for 127.0.0.1 with the system openssl tool."""
    openssl = shutil.which("openssl")
    if not openssl:
        raise RuntimeError("openssl is not available to create the loopback certificate.")
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True, timeout=30)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


def _page(title: str, message: str, ok: bool) -> bytes:
    colour = "#148574" if ok else "#c85b4f"
    link = f'<p><a href="{DONE_URL}">Back to Bullward</a></p>'
    body = (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f'<body style="font:16px system-ui;max-width:32rem;margin:4rem auto;padding:0 1rem">'
            f'<h1 style="color:{colour}">{html.escape(title)}</h1><p>{html.escape(message)}</p>{link}</body>')
    head = (f"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(body.encode())}\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n")
    return head.encode() + body.encode()


async def _serve(client, callback: str, timeout: float) -> None:
    parts = urlsplit(callback)
    port = parts.port or 443
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    workdir = Path(tempfile.mkdtemp(prefix="bullward-schwab-"))
    try:
        context = await asyncio.to_thread(_make_context, workdir)
    except Exception as error:  # noqa: BLE001 - degrade to the paste flow
        log.warning("Schwab callback listener could not start (%s).", type(error).__name__)
        shutil.rmtree(workdir, ignore_errors=True)
        return
    shutil.rmtree(workdir, ignore_errors=True)  # the context holds the key in memory now

    async def handle(reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            line = raw[:MAX_REQUEST_BYTES].split(b"\r\n", 1)[0].decode("latin-1")
            method, _, rest = line.partition(" ")
            target = rest.rpartition(" ")[0]
            if method != "GET" or ("code=" not in target and "error=" not in target):
                writer.write(_page("Waiting for Schwab", "Nothing to do here yet.", True))
            else:
                try:
                    await client.authorize(f"{parts.scheme}://{parts.netloc}{target}")
                    writer.write(_page("Schwab connected", "You can close this tab and return to Bullward.", True))
                    if not done.done():
                        done.set_result(True)
                except Exception as error:  # noqa: BLE001 - never echo upstream details
                    message = getattr(error, "args", [""])[0] if error.args else type(error).__name__
                    writer.write(_page("Schwab login failed", str(message)[:200], False))
                    log.warning("Schwab callback exchange failed (%s).", type(error).__name__)
            await writer.drain()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    try:
        server = await asyncio.start_server(handle, "127.0.0.1", port, ssl=context)
    except OSError as error:
        log.warning("Schwab callback listener could not bind port %s (%s).", port, type(error).__name__)
        return
    log.info("Schwab callback listener open on 127.0.0.1:%s for up to %ss.", port, int(timeout))
    try:
        await asyncio.wait_for(done, timeout=timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        await asyncio.sleep(0.5)  # let the browser finish reading the response
        server.close()
        await server.wait_closed()
        log.info("Schwab callback listener closed.")


def start(client, callback: str, timeout: float = LISTEN_SECONDS) -> bool:
    """Start the listener unless one is already running. Needs a running event loop."""
    global _task
    if _task is not None and not _task.done():
        return False
    if urlsplit(callback).hostname != "127.0.0.1":
        return False
    _task = asyncio.get_running_loop().create_task(_serve(client, callback, timeout))
    return True
