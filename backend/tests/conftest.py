"""Shared pytest fixtures, isolation guards, and per-test watchdog for Bullward backend tests.

All unit tests run offline against isolated temporary directories and mocked transports:
- Real socket connections are blocked by default; opt into loopback via ``@pytest.mark.loopback``
  or live brokerage checks via ``@pytest.mark.live`` + ``--run-live`` / ``-m live``.
- Real ``backend/data`` files are protected from reads and writes unless ``@pytest.mark.live``.
- Every test phase runs under a signal-based watchdog (no external plugin) so hung threads,
  loops, or locks fail fast instead of stalling the test runner.
"""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import functools
import http.client
import inspect
import io
import ipaddress
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import sys
import _thread
import threading
from typing import Any
from urllib.parse import unquote, urlsplit
import urllib.request

import httpx2 as httpx
import pytest

from backend import ai_router, costs, data_source, database, schwab, settings
from backend.brokers import redaction as broker_redaction, service as broker_service

# Ensure `from backend.tests.conftest import ...` resolves to the exact module pytest loaded,
# even when `backend` is a namespace package and pytest loads conftest as `tests.conftest`.
if __name__ != "backend.tests.conftest":
    sys.modules.setdefault("backend.tests.conftest", sys.modules[__name__])


REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_DATA_DIR = (REPO_ROOT / "backend" / "data").resolve()
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_CLOCK_START = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})


class TestTimeoutError(BaseException):
    """Raised by the conftest watchdog when a test exceeds its time budget.

    Derives from BaseException (like KeyboardInterrupt) so code under test that catches ``Exception`` or
    ``TimeoutError`` (poll loops, stream readers, exit monitors) cannot swallow the one-shot alarm. pytest and
    unittest still report it as an ordinary test failure."""

    __test__ = False


class NetworkBlockedError(RuntimeError):
    """Raised when a unit test attempts a disallowed socket operation."""


class RealDataAccessError(RuntimeError):
    """Raised when a unit test attempts to access files inside real backend/data."""


def _default_timeout() -> float:
    raw = os.environ.get("BULLWARD_TEST_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("bullward")
    group.addoption(
        "--test-timeout",
        action="store",
        type=float,
        default=_default_timeout(),
        help="Per-test watchdog timeout in seconds (0 disables; default: 30 or BULLWARD_TEST_TIMEOUT).",
    )
    group.addoption(
        "--run-live",
        action="store_true",
        default=False,
        help="Allow tests marked @pytest.mark.live to execute against live endpoints.",
    )
    group.addoption(
        "--reverse-order",
        action="store_true",
        default=False,
        help="Run collected tests in reverse order to surface hidden order dependence.",
    )


def _live_requested(config: pytest.Config) -> bool:
    if config.getoption("--run-live"):
        return True
    markexpr = (config.getoption("-m", default="") or "").strip()
    if not markexpr:
        return False
    # Treat `-m live` or `-m "live and ..."` as explicit opt-in, but not `-m "not live"`.
    if re.search(r"\bnot\s+live\b", markexpr):
        return False
    return bool(re.search(r"\blive\b", markexpr))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--reverse-order"):
        items.reverse()
    if _live_requested(config):
        return
    skip_live = pytest.mark.skip(reason="live test skipped by default; pass --run-live or -m live")
    for item in items:
        if item.get_closest_marker("live") is not None:
            item.add_marker(skip_live)


# ---------------------------------------------------------------------------
# Per-test watchdog (no external plugin)
# ---------------------------------------------------------------------------


def _item_timeout(item: pytest.Item) -> float:
    marker = item.get_closest_marker("timeout")
    if marker is not None:
        if marker.args:
            return max(0.0, float(marker.args[0]))
        if "seconds" in marker.kwargs:
            return max(0.0, float(marker.kwargs["seconds"]))
    base = max(0.0, float(item.config.getoption("--test-timeout")))
    if base == 0.0:
        return 0.0
    if item.get_closest_marker("live") is not None:
        return max(base, 60.0)
    return base


@contextmanager
def watchdog(seconds: float, label: str = "test"):
    """Fail fast with TestTimeoutError if the wrapped block exceeds ``seconds``."""
    if seconds <= 0:
        yield
        return

    if hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread():
        def _on_alarm(signum, frame):  # noqa: ARG001
            raise TestTimeoutError(f"Test timed out after {seconds:.2f}s ({label}).")

        previous_handler = signal.getsignal(signal.SIGALRM)
        previous_remaining, previous_interval = signal.getitimer(signal.ITIMER_REAL)
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_remaining > 0:
                signal.setitimer(signal.ITIMER_REAL, previous_remaining, previous_interval)
        return

    # Fallback when SIGALRM is unavailable (e.g. non-POSIX or non-main thread).
    fired = threading.Event()

    def _interrupt() -> None:
        fired.set()
        _thread.interrupt_main()

    timer = threading.Timer(seconds, _interrupt)
    timer.daemon = True
    timer.start()
    try:
        yield
    except KeyboardInterrupt as exc:
        if fired.is_set():
            raise TestTimeoutError(f"Test timed out after {seconds:.2f}s ({label}).") from exc
        raise
    finally:
        timer.cancel()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item: pytest.Item):
    timeout = _item_timeout(item)
    budget = min(timeout, 15.0) if timeout > 0 else 0.0
    with watchdog(budget, f"setup {item.nodeid}"):
        yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    timeout = _item_timeout(item)
    with watchdog(timeout, f"call {item.nodeid}"):
        yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):  # noqa: ARG001
    timeout = _item_timeout(item)
    budget = min(timeout, 15.0) if timeout > 0 else 0.0
    with watchdog(budget, f"teardown {item.nodeid}"):
        yield


# ---------------------------------------------------------------------------
# Network and real-data isolation guards
# ---------------------------------------------------------------------------


def _host_text(host: Any) -> str | None:
    if isinstance(host, (bytes, bytearray)):
        try:
            host = bytes(host).decode("idna")
        except UnicodeError:
            return None
    if not isinstance(host, str):
        return None
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.partition("%")[0]  # drop an IPv6 zone id


def _extract_host(address: Any) -> str | None:
    if isinstance(address, tuple) and address:
        return _host_text(address[0])
    return None


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost" or host in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # any other name, e.g. "127.evil.com" or "localhost.evil.com"
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


def _is_ip_literal(host: str | None) -> bool:
    try:
        ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return True


def _is_loopback_address(address: Any) -> bool:
    return _is_loopback_host(_extract_host(address))


def _is_inet_socket(sock: socket.socket) -> bool:
    try:
        return sock.family in (socket.AF_INET, socket.AF_INET6)
    except OSError:
        return True


@pytest.fixture(autouse=True)
def _guard_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Block real socket connect/bind calls unless opted in via @pytest.mark.loopback or live."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return

    allow_loopback = request.node.get_closest_marker("loopback") is not None
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_bind = socket.socket.bind
    orig_sendto = socket.socket.sendto
    orig_create_connection = socket.create_connection
    orig_getaddrinfo = socket.getaddrinfo
    orig_gethostbyname = socket.gethostbyname
    orig_gethostbyname_ex = socket.gethostbyname_ex

    def _check(op: str, address: Any, sock: socket.socket | None = None) -> None:
        if sock is not None and not _is_inet_socket(sock):
            return
        if allow_loopback and _is_loopback_address(address):
            return
        hint = (
            "Use the mock_transport fixture (httpx2.MockTransport) or mark loopback tests "
            "with @pytest.mark.loopback."
        )
        raise NetworkBlockedError(f"Real socket {op} to {address!r} is blocked in unit tests. {hint}")

    def guarded_connect(self: socket.socket, address: Any):
        _check("connect", address, self)
        return orig_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any):
        _check("connect_ex", address, self)
        return orig_connect_ex(self, address)

    def guarded_bind(self: socket.socket, address: Any):
        _check("bind", address, self)
        return orig_bind(self, address)

    def guarded_sendto(self: socket.socket, *args: Any, **kwargs: Any):
        address = args[-1] if args else kwargs.get("address")
        _check("sendto", address, self)
        return orig_sendto(self, *args, **kwargs)

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any):
        _check("create_connection", address, None)
        return orig_create_connection(address, *args, **kwargs)

    def _check_lookup(op: str, host: Any) -> None:
        # Name lookups can leave the machine (DNS). Allow the empty/None host, localhost and numeric
        # literals (resolved locally, and any connect is still guarded above); block every other name.
        if host is None:
            return
        text = _host_text(host)
        if text == "" or _is_loopback_host(text) or _is_ip_literal(text):
            return
        raise NetworkBlockedError(f"Real DNS {op} for {host!r} is blocked in unit tests. "
                                  "Use the mock_transport fixture (httpx2.MockTransport).")

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any):
        _check_lookup("getaddrinfo", host)
        return orig_getaddrinfo(host, *args, **kwargs)

    def guarded_gethostbyname(host: Any):
        _check_lookup("gethostbyname", host)
        return orig_gethostbyname(host)

    def guarded_gethostbyname_ex(host: Any):
        _check_lookup("gethostbyname_ex", host)
        return orig_gethostbyname_ex(host)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", guarded_gethostbyname)
    monkeypatch.setattr(socket, "gethostbyname_ex", guarded_gethostbyname_ex)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket.socket, "bind", guarded_bind)
    monkeypatch.setattr(socket.socket, "sendto", guarded_sendto)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield


# ---------------------------------------------------------------------------
# Production trading trap
# ---------------------------------------------------------------------------

# Written out here on purpose, not imported from the code under test: adding a route there must fail until this list is
# reviewed as well. No order, preview, cancel, replace or token path belongs in it.
WEBULL_PRODUCTION_ALLOWED = frozenset({
    ("GET", "/market-data/stocks/snapshots/list"), ("POST", "/market-data/stocks/bars/list"),
    ("GET", "/market-data/options/snapshots/list"), ("GET", "/market-data/crypto/snapshots/list"),
    ("GET", "/market-data/fundamentals/fund-dividends/get"),
    ("GET", "/market-data/fundamentals/fund-splits/get"),
    ("GET", "/market-data/fundamentals/dividend-calendars/list"),
    ("GET", "/trading/accounts/list"), ("GET", "/trading/assets/balances/get"),
    ("GET", "/trading/assets/positions/list"), ("GET", "/trading/orders/open-orders/list"),
    ("GET", "/trading/orders/historical-orders/list"), ("GET", "/trading/orders/get"),
})
SCHWAB_WRITE_ALLOWED = frozenset({("POST", "/v1/oauth/token")})
WEBULL_SANDBOX_HOSTS = frozenset({"sandbox.webull.com", "api.sandbox.webull.com"})
VIOLATIONS: list[str] = []      # reported and emptied after each test, whoever swallowed the exception


class ProductionTradingError(RuntimeError):
    """Raised when a test builds or sends a request that could change something at a production broker."""


def production_violation(method: str, url: str) -> str | None:
    """Why a test may not build or send this request, or None. Only the exact sandbox hosts are not production. Allowed
    paths are compared exactly after decoding, so one with dot segments never matches."""
    parts = urlsplit(url)
    host, path, method = (parts.hostname or "").rstrip(".").lower(), unquote(parts.path), method.upper()
    if host == "schwabapi.com" or host.endswith(".schwabapi.com"):
        blocked = method != "GET" and (method, path) not in SCHWAB_WRITE_ALLOWED
    elif (host == "webull.com" or host.endswith(".webull.com")) and host not in WEBULL_SANDBOX_HOSTS:
        blocked = (method, path) not in WEBULL_PRODUCTION_ALLOWED
    else:
        return None
    return f"Test made a production broker request that is not read-only: {method} {host}{path}" if blocked else None


def _check_production(method: str, url: str) -> None:
    if problem := production_violation(method, url):
        VIOLATIONS.append(problem)
        raise ProductionTradingError(problem)


def _check_httpx(request: httpx.Request) -> None:
    url = request.url       # as it goes on the wire: the encoded host and path
    _check_production(str(request.method), f"{url.scheme}://{url.raw_host.decode()}{url.raw_path.decode()}")


@pytest.fixture(scope="session", autouse=True)
def _production_trap_installed():
    """Checks every request when it is built and again when it is sent, because it can be changed in between: at the
    HTTP client, at its transports (mocked or not), in urllib and in ``http.client`` (also under requests and urllib3).
    For the whole session, live tests and wider fixtures included."""
    patch = pytest.MonkeyPatch()
    orig_request, orig_urllib = httpx.Request.__init__, urllib.request.Request.__init__
    orig_open, orig_putrequest = urllib.request.OpenerDirector.open, http.client.HTTPConnection.putrequest

    def guarded_request(self, method, url, *args, **kwargs):
        _check_production(str(method), str(url))
        orig_request(self, method, url, *args, **kwargs)

    def guarded_urllib(self, url, data=None, *args, **kwargs):
        orig_urllib(self, url, data, *args, **kwargs)
        _check_production(self.get_method(), self.full_url)

    def guarded_open(self, fullurl, data=None, *args, **kwargs):
        if isinstance(fullurl, str):
            _check_production("GET" if data is None else "POST", fullurl)
        else:
            method = fullurl.get_method()
            _check_production("POST" if data is not None and method == "GET" else method, fullurl.full_url)
        return orig_open(self, fullurl, data, *args, **kwargs)

    def guarded_putrequest(self, method, url, *args, **kwargs):
        # The connection decides who receives this. A request line may name another host (absolute form), and then the
        # connection may also be a proxy that forwards it there, so both are checked.
        absolute = re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", url)
        if absolute:
            _check_production(method, url)
        path = urlsplit(url).path if absolute else url
        for host in {self.host, self._tunnel_host or self.host}:
            _check_production(method, f"https://{host}/{path.lstrip('/')}")
        return orig_putrequest(self, method, url, *args, **kwargs)

    def guard_send(owner, name):
        original = getattr(owner, name)

        @functools.wraps(original)
        def guarded(self, request, *args, **kwargs):    # also fine for a coroutine function: its coroutine is returned
            _check_httpx(request)
            return original(self, request, *args, **kwargs)
        patch.setattr(owner, name, guarded)

    patch.setattr(httpx.Request, "__init__", guarded_request)
    patch.setattr(urllib.request.Request, "__init__", guarded_urllib)
    patch.setattr(urllib.request.OpenerDirector, "open", guarded_open)
    patch.setattr(http.client.HTTPConnection, "putrequest", guarded_putrequest)
    for client in (httpx.Client, httpx.AsyncClient):
        guard_send(client, "send")
        guard_send(client, "_send_single_request")      # after event hooks, auth and redirects, for any transport
    guard_send(httpx.HTTPTransport, "handle_request")
    guard_send(httpx.AsyncHTTPTransport, "handle_async_request")
    guard_send(httpx.MockTransport, "handle_request")
    guard_send(httpx.MockTransport, "handle_async_request")
    yield
    patch.undo()
    _report_violations()


def _report_violations() -> None:
    if VIOLATIONS:
        found = "; ".join(dict.fromkeys(VIOLATIONS))
        VIOLATIONS.clear()
        pytest.fail(found, pytrace=False)


@pytest.fixture(autouse=True)
def production_trap(_production_trap_installed):
    """Fails the test that made a production request which is not read-only, even when the code under test swallowed the
    exception. Yields the list of violations; only the trap's own tests may clear it."""
    yield VIOLATIONS
    _report_violations()


def _check_not_real_data(target: Any, op: str) -> None:
    if isinstance(target, int) or target is None:
        return
    try:
        raw = os.fsdecode(target)
    except TypeError:
        return
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return
    if raw.startswith("file:"):
        raw = raw[5:].split("?", 1)[0]
    try:
        resolved = Path(raw).resolve(strict=False)
    except (OSError, ValueError):
        return
    if resolved == REAL_DATA_DIR or resolved.is_relative_to(REAL_DATA_DIR):
        raise RealDataAccessError(
            f"Unit test attempted {op} on real backend/data path {resolved}. "
            "Use the temp_db fixture or tmp_path instead."
        )


@pytest.fixture(autouse=True)
def _guard_real_data(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """Redirect default data env vars to tmp_path and block I/O under real backend/data."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return

    isolated = tmp_path / "_isolated_data"
    isolated.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("INVEST_OBSERVATIONS_DB", str(isolated / "observations.sqlite3"))
    monkeypatch.setenv("SCHWAB_TOKEN_PATH", str(isolated / "schwab-token.json"))
    monkeypatch.setenv("INVEST_LIVE_FEED", "0")
    # A developer's local .env (INVEST_DATA_SOURCE, SCHWAB_LIVE_ORDERS, keys...) must not leak into tests.
    monkeypatch.setattr(settings, "ENV_FILE", isolated / ".env")
    # No calibration file means the default cost table, unless a test writes its own.
    monkeypatch.setattr(costs, "CALIBRATION_PATH", isolated / "spread_calibration.json")
    _reset_singletons()

    orig_open = builtins.open
    orig_io_open = io.open
    orig_os_open = os.open
    orig_sqlite_connect = sqlite3.connect
    orig_os_replace = os.replace
    orig_os_remove = os.remove
    orig_os_unlink = os.unlink
    orig_os_rename = os.rename

    def guarded_open(file, *args, **kwargs):
        _check_not_real_data(file, "open")
        return orig_open(file, *args, **kwargs)

    def guarded_io_open(file, *args, **kwargs):
        _check_not_real_data(file, "io.open")
        return orig_io_open(file, *args, **kwargs)

    def guarded_os_open(path, *args, **kwargs):
        _check_not_real_data(path, "os.open")
        return orig_os_open(path, *args, **kwargs)

    def guarded_sqlite_connect(db_path, *args, **kwargs):
        _check_not_real_data(db_path, "sqlite3.connect")
        return orig_sqlite_connect(db_path, *args, **kwargs)

    def guarded_os_replace(src, dst, *args, **kwargs):
        _check_not_real_data(src, "os.replace")
        _check_not_real_data(dst, "os.replace")
        return orig_os_replace(src, dst, *args, **kwargs)

    def guarded_os_remove(path, *args, **kwargs):
        _check_not_real_data(path, "os.remove")
        return orig_os_remove(path, *args, **kwargs)

    def guarded_os_unlink(path, *args, **kwargs):
        _check_not_real_data(path, "os.unlink")
        return orig_os_unlink(path, *args, **kwargs)

    def guarded_os_rename(src, dst, *args, **kwargs):
        _check_not_real_data(src, "os.rename")
        _check_not_real_data(dst, "os.rename")
        return orig_os_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", guarded_os_rename)
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_io_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(sqlite3, "connect", guarded_sqlite_connect)
    monkeypatch.setattr(os, "replace", guarded_os_replace)
    monkeypatch.setattr(os, "remove", guarded_os_remove)
    monkeypatch.setattr(os, "unlink", guarded_os_unlink)
    try:
        yield
    finally:
        _reset_singletons()


def _reset_singletons() -> None:
    """Fresh data-source resolver and an unbuilt Schwab client, so no test inherits another's state."""
    data_source.set_resolver(None)
    schwab.set_client(None)
    # AI router: no breaker, health cache, memory ledger, transport or database path carries between tests.
    ai_router.reset_state()
    ai_router.install_transport(None)
    ai_router.configure(None, memory=True)
    broker_service.set_service(None)
    broker_redaction.clear()


# ---------------------------------------------------------------------------
# Reusable fixtures: temp database, fake clock, httpx2 MockTransport helper
# ---------------------------------------------------------------------------


def _init_database(path: Path, kind: str = database.PRIMARY) -> Path:
    initializer = getattr(database, "initialize_database", None)
    if callable(initializer) and kind == database.PRIMARY:
        initializer(path)
    else:
        database.migrate_database(path, kind=kind)
    return path


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    """Create and migrate an isolated primary SQLite database in WAL mode."""
    return _init_database(tmp_path / "bullward-test.sqlite3", kind=database.PRIMARY)


@pytest.fixture
def temp_bars_db(tmp_path: Path) -> Path:
    """Create and migrate an isolated bars-only SQLite database in WAL mode."""
    return _init_database(tmp_path / "bullward-bars.sqlite3", kind=database.BARS)


class FakeClock:
    """Deterministic test clock supporting epoch floats, UTC datetimes, ms, and async sleep."""

    def __init__(self, start: float | datetime = DEFAULT_CLOCK_START) -> None:
        self._epoch = self._to_epoch(start)
        self.sleeps: list[float] = []

    @staticmethod
    def _to_epoch(value: float | datetime) -> float:
        if isinstance(value, datetime):
            dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
            return dt.astimezone(UTC).timestamp()
        return float(value)

    @property
    def epoch(self) -> float:
        return self._epoch

    @property
    def now(self) -> datetime:
        return datetime.fromtimestamp(self._epoch, UTC)

    def utc(self) -> datetime:
        return self.now

    def time(self) -> float:
        return self._epoch

    def ms(self) -> int:
        return int(self._epoch * 1000)

    def __call__(self) -> float:
        return self._epoch

    def set(self, value: float | datetime) -> float:
        self._epoch = self._to_epoch(value)
        return self._epoch

    def advance(
        self,
        seconds: float = 0.0,
        *,
        minutes: float = 0.0,
        hours: float = 0.0,
        days: float = 0.0,
    ) -> float:
        delta = timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days).total_seconds()
        self._epoch += delta
        return self._epoch

    async def sleep(self, seconds: float) -> None:
        delay = float(seconds)
        self.sleeps.append(delay)
        self._epoch += delay
        await asyncio.sleep(0)


@pytest.fixture
def fake_clock() -> FakeClock:
    """Provide a deterministic UTC/epoch/monotonic fake clock starting 2026-12-16T15:00:00Z."""
    return FakeClock()


class MockHttpTransport:
    """Reusable httpx2.MockTransport helper with route matching, request recording, and client cleanup.

    Route keys may be a path string (``"/marketdata/v1/quotes"``), a ``(method, path)`` tuple
    (``("POST", "/v1/oauth/token")``), or a full URL string. Route values may be an
    ``httpx.Response``, a JSON-serializable dict/list (wrapped as HTTP 200 JSON), a ``(status, json)``
    tuple, an Exception to raise, or a sync/async callable ``(request) -> Response``.
    """

    def __init__(
        self,
        routes: Mapping[str | tuple[str, str], Any] | None = None,
        *,
        handler: Callable[[httpx.Request], Any] | None = None,
        default_status: int = 404,
        default_json: Any = None,
    ) -> None:
        self.routes: dict[str | tuple[str, str], Any] = dict(routes or {})
        self.handler = handler
        self.default_status = default_status
        self.default_json = {"error": "not found"} if default_json is None else default_json
        self.requests: list[httpx.Request] = []
        self._sync_clients: list[httpx.Client] = []
        self._async_clients: list[httpx.AsyncClient] = []

    def _lookup(self, request: httpx.Request) -> Any:
        method = request.method.upper()
        path = request.url.path
        full = str(request.url)
        for key in ((method, full), (method, path), full, path):
            if key in self.routes:
                return self.routes[key]
        return None

    def _coerce(self, value: Any) -> httpx.Response:
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, httpx.Response):
            return value
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], int):
            status, payload = value
            if isinstance(payload, (dict, list)):
                return httpx.Response(status, json=payload)
            return httpx.Response(status, text=str(payload))
        if isinstance(value, (dict, list)):
            return httpx.Response(200, json=value)
        if value is None:
            return httpx.Response(self.default_status, json=self.default_json)
        return httpx.Response(200, text=str(value))

    def handle_sync(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            result = self.handler(request)
            if inspect.isawaitable(result):
                raise TypeError("Async handler used with sync transport; use .async_transport instead.")
            return self._coerce(result)
        target = self._lookup(request)
        if callable(target):
            result = target(request)
            if inspect.isawaitable(result):
                raise TypeError("Async route callable used with sync transport; use .async_transport.")
            return self._coerce(result)
        return self._coerce(target)

    async def handle_async(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            result = self.handler(request)
            if inspect.isawaitable(result):
                result = await result
            return self._coerce(result)
        target = self._lookup(request)
        if callable(target):
            result = target(request)
            if inspect.isawaitable(result):
                result = await result
            return self._coerce(result)
        return self._coerce(target)

    @property
    def transport(self) -> httpx.MockTransport:
        """Return an httpx2.MockTransport backed by the synchronous dispatcher."""
        return httpx.MockTransport(self.handle_sync)

    @property
    def async_transport(self) -> httpx.MockTransport:
        """Return an httpx2.MockTransport backed by the asynchronous dispatcher."""
        return httpx.MockTransport(self.handle_async)

    def client(self, **kwargs: Any) -> httpx.Client:
        cli = httpx.Client(transport=self.transport, **kwargs)
        self._sync_clients.append(cli)
        return cli

    def async_client(self, **kwargs: Any) -> httpx.AsyncClient:
        cli = httpx.AsyncClient(transport=self.async_transport, **kwargs)
        self._async_clients.append(cli)
        return cli

    def close(self) -> None:
        while self._sync_clients:
            self._sync_clients.pop().close()
        while self._async_clients:
            cli = self._async_clients.pop()
            if getattr(cli, "is_closed", False):
                continue
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(cli.aclose())
            else:
                loop.create_task(cli.aclose())


@pytest.fixture
def mock_transport():
    """Factory creating MockHttpTransport instances with automatic client cleanup."""
    created: list[MockHttpTransport] = []

    def _make(
        routes: Mapping[str | tuple[str, str], Any] | None = None,
        *,
        handler: Callable[[httpx.Request], Any] | None = None,
        default_status: int = 404,
        default_json: Any = None,
    ) -> MockHttpTransport:
        helper = MockHttpTransport(
            routes,
            handler=handler,
            default_status=default_status,
            default_json=default_json,
        )
        created.append(helper)
        return helper

    yield _make

    for helper in created:
        helper.close()
