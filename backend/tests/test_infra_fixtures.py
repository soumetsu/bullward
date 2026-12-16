"""Verification tests for pytest configuration, shared conftest fixtures, guards, and watchdog."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time

import httpx2 as httpx
import pytest

from backend import data_source, database, massive_data, schwab, settings
from backend.tests.conftest import (
    REAL_DATA_DIR,
    REPO_ROOT,
    _is_loopback_address,
    _reset_singletons,
    NetworkBlockedError,
    RealDataAccessError,
    TestTimeoutError,
    watchdog,
)


def test_temp_db_initializes_primary_schema_in_wal_mode(temp_db: Path) -> None:
    assert temp_db.exists()
    assert not temp_db.resolve().is_relative_to(REAL_DATA_DIR)
    with closing(sqlite3.connect(temp_db)) as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert journal.lower() == "wal"
    assert version == database.SCHEMA_VERSION
    assert {"observations", "paper_accounts", "paper_automation_runs"} <= tables


def test_temp_bars_db_initializes_bars_schema_only(temp_bars_db: Path) -> None:
    with closing(sqlite3.connect(temp_bars_db)) as conn:
        kind = conn.execute("SELECT kind FROM schema_metadata").fetchone()[0]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert kind == database.BARS
    assert {"observations", "webull_bars", "schema_metadata"} <= tables
    assert "paper_accounts" not in tables


async def test_fake_clock_and_asyncio_auto_mode(fake_clock) -> None:
    # Plain async def works without @pytest.mark.asyncio because asyncio_mode = auto.
    start = fake_clock.epoch
    assert fake_clock() == start
    assert fake_clock.now == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    assert fake_clock.ms() == int(start * 1000)

    fake_clock.advance(seconds=30, minutes=2)
    assert fake_clock() == start + 150.0

    await fake_clock.sleep(5.5)
    assert fake_clock.sleeps == [5.5]
    assert fake_clock() == start + 155.5

    target = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    fake_clock.set(target)
    assert fake_clock.now == target


async def test_mock_transport_sync_and_async_routes(mock_transport) -> None:
    helper = mock_transport(
        {
            "/v1/ping": {"pong": True},
            ("POST", "/v1/orders"): (201, {"id": "paper-1"}),
            "/v1/echo": lambda req: httpx.Response(200, json={"q": req.url.params.get("sym")}),
        }
    )
    sync_client = helper.client(base_url="https://mock.bullward.invalid")
    assert sync_client.get("/v1/ping").json() == {"pong": True}
    assert sync_client.post("/v1/orders").status_code == 201
    assert sync_client.get("/v1/missing").status_code == 404

    async_client = helper.async_client(base_url="https://mock.bullward.invalid")
    resp = await async_client.get("/v1/echo", params={"sym": "SPY"})
    assert resp.json() == {"q": "SPY"}
    assert len(helper.requests) == 4


def test_network_guard_blocks_connect_and_bind_by_default() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(NetworkBlockedError):
            sock.connect(("198.51.100.1", 443))
        with pytest.raises(NetworkBlockedError):
            sock.bind(("127.0.0.1", 0))
    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("198.51.100.1", 80), timeout=1)


@pytest.mark.loopback
def test_loopback_marker_allows_loopback_but_still_blocks_external() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        assert sock.getsockname()[0] == "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(NetworkBlockedError):
            sock.connect(("198.51.100.1", 443))


def test_real_data_guard_blocks_open_and_sqlite_and_redirects_env() -> None:
    assert not Path(os.environ["INVEST_OBSERVATIONS_DB"]).resolve().is_relative_to(REAL_DATA_DIR)
    assert not Path(os.environ["SCHWAB_TOKEN_PATH"]).resolve().is_relative_to(REAL_DATA_DIR)

    forbidden = REAL_DATA_DIR / "schwab-token.json"
    with pytest.raises(RealDataAccessError):
        open(forbidden, "r", encoding="utf-8")
    with pytest.raises(RealDataAccessError):
        forbidden.read_text(encoding="utf-8")
    with pytest.raises(RealDataAccessError):
        sqlite3.connect(REAL_DATA_DIR / "market-observations.sqlite3")


def test_watchdog_interrupts_hung_block_fast() -> None:
    started = time.monotonic()
    with pytest.raises(TestTimeoutError, match="timed out"):
        with watchdog(0.08, "intentional-hang"):
            time.sleep(2.0)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0


def test_watchdog_interrupts_hung_coroutine_fast() -> None:
    started = time.monotonic()
    with pytest.raises(TestTimeoutError, match="timed out"):
        with watchdog(0.08, "intentional-async-hang"):
            asyncio.run(asyncio.sleep(2.0))
    elapsed = time.monotonic() - started
    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# Review fixes (worker fix-review-b): watchdog cannot be swallowed; guard gaps closed
# ---------------------------------------------------------------------------


def test_watchdog_error_is_not_an_exception_subclass() -> None:
    assert issubclass(TestTimeoutError, BaseException)
    assert not issubclass(TestTimeoutError, Exception)  # so `except Exception` / `except TimeoutError` miss it


def test_watchdog_is_not_swallowed_by_broad_exception_handlers() -> None:
    started = time.monotonic()
    with pytest.raises(TestTimeoutError, match="timed out"):
        with watchdog(0.08, "swallowing-loop"):
            while time.monotonic() - started < 2.0:  # like a poll loop that logs and retries on any error
                try:
                    time.sleep(0.5)
                except Exception:  # noqa: BLE001 - the point of the test
                    pass
    assert time.monotonic() - started < 1.0


def test_pytest_reports_watchdog_timeout_as_failure_and_cleans_up(tmp_path: Path) -> None:
    test_file = tmp_path / "test_hang_probe.py"
    test_file.write_text(textwrap.dedent("""
        import signal, time
        from backend.tests.conftest import watchdog

        def test_hangs():
            with watchdog(0.1, "probe"):
                while True:
                    try:
                        time.sleep(0.5)
                    except Exception:
                        pass

        def test_next_runs_clean():
            assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
            assert signal.getsignal(signal.SIGALRM) in (signal.SIG_DFL, signal.default_int_handler)
    """), encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", str(test_file)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "1 failed, 1 passed" in output, output
    assert "TestTimeoutError" in output, output


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (("127.0.0.1", 80), True),
        (("127.0.0.2", 80), True),
        ((b"127.0.0.1", 80), True),
        (("::1", 80, 0, 0), True),
        (("::ffff:127.0.0.1", 80, 0, 0), True),
        (("LOCALHOST", 80), True),
        ((b"localhost", 80), True),
        (("127.evil.com", 80), False),
        ((b"127.evil.com", 80), False),
        (("localhost.evil.com", 80), False),
        (("198.51.100.1", 80), False),
        (("", 80), False),
        ("127.0.0.1", False),
    ],
)
def test_loopback_detection_is_exact(address, expected) -> None:
    assert _is_loopback_address(address) is expected


@pytest.mark.loopback
def test_loopback_marker_blocks_lookalike_hostnames() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(NetworkBlockedError):
            sock.connect(("127.evil.com", 443))


def test_dns_lookups_of_external_names_are_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("api.massive.com", 443)
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo(b"api.schwabapi.com", 443)
    with pytest.raises(NetworkBlockedError):
        socket.gethostbyname("example.com")
    with pytest.raises(NetworkBlockedError):
        socket.gethostbyname_ex("example.com")
    # Numeric literals resolve locally (no DNS); connects to them are still guarded separately.
    assert socket.getaddrinfo("127.0.0.1", 80, type=socket.SOCK_STREAM)
    assert socket.gethostbyname("127.0.0.1") == "127.0.0.1"


def test_local_env_file_is_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings.ENV_FILE != REPO_ROOT / ".env"
    assert settings.ENV_FILE.resolve().is_relative_to(tmp_path.resolve())
    monkeypatch.delenv("INVEST_DATA_SOURCE", raising=False)
    monkeypatch.delenv("SCHWAB_LIVE_ORDERS", raising=False)
    assert settings.setting("INVEST_DATA_SOURCE") == ""
    assert settings.setting("SCHWAB_LIVE_ORDERS") == ""


def test_rename_into_real_data_is_blocked(tmp_path: Path) -> None:
    src = tmp_path / "scratch.json"
    src.write_text("{}", encoding="utf-8")
    with pytest.raises(RealDataAccessError):
        os.rename(src, REAL_DATA_DIR / "schwab-token.json")
    with pytest.raises(RealDataAccessError):
        os.rename(REAL_DATA_DIR / "schwab-token.json", tmp_path / "stolen.json")
    assert src.exists()


def test_singletons_a_pollute() -> None:
    data_source.get_resolver().note_failure("rate_limited")
    schwab.set_client(object())
    massive_data.set_client(object())


def test_singletons_b_are_reset_between_tests() -> None:
    assert schwab._client is None
    assert massive_data._client is None
    assert data_source.get_resolver().cooldown() is None


def test_reset_singletons_helper() -> None:
    data_source.get_resolver().note_failure("rate_limited")
    schwab.set_client(object())
    massive_data.set_client(object())
    _reset_singletons()
    assert (schwab._client, massive_data._client) == (None, None)
    assert data_source.get_resolver().cooldown() is None
