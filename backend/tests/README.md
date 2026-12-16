# Bullward Backend Test Suite

Fast, deterministic, offline tests covering Bullward's server-side execution engine, risk/exit controls, backtester, data feeds, and SQLite migrations.

## How to Run

Use the checkout's local Python packages (`PYTHONPATH=.bullward-local/python`, or `<main-checkout>/.bullward-local/python` from a child worktree).

```sh
# Recommended: pytest with branch coverage + per-module threshold checks
PYTHONPATH=.bullward-local/python python3 -m scripts.run_tests

# Plain pytest (quiet)
PYTHONPATH=.bullward-local/python python3 -m pytest -q

# Standard library unittest discovery (all unittest.TestCase suites stay compatible)
PYTHONPATH=.bullward-local/python python3 -m unittest discover -s backend/tests -t .

# Fast inner-loop run (skip slow walk-forward tests)
PYTHONPATH=.bullward-local/python python3 -m pytest -m "not slow" -q

# Constrained sandbox run (skip thread / ThreadPoolExecutor / asyncio.to_thread tests)
PYTHONPATH=.bullward-local/python python3 -m pytest -m "not thread" -q

# Order-independence checks (no random plugin, and reversed order)
PYTHONPATH=.bullward-local/python python3 -m pytest -p no:randomly -q
PYTHONPATH=.bullward-local/python python3 -m pytest --reverse-order -q
```

### Runner Options (`conftest.py` and `scripts/run_tests.py`)

- `--test-timeout <seconds>` (or `BULLWARD_TEST_TIMEOUT`): per-test watchdog budget in seconds (default `30`, `0` disables). Implemented directly in `backend/tests/conftest.py` with no external plugin.
- `--reverse-order`: runs collected tests in reverse order to surface hidden shared-state dependencies.
- `--run-live`: opts into `@pytest.mark.live` tests and lifts the offline socket/data guards for those tests only.
- `scripts/run_tests.py --report-dir <dir>`: overrides the out-of-tree coverage output directory (defaults to `<system-temp>/bullward-coverage`, or `BULLWARD_COVERAGE_DIR`).
- `scripts/run_tests.py --no-enforce`: prints the target coverage table without failing on thresholds (useful when filtering with `-k` or `-m`).

## Markers

Registered in `pytest.ini` (`--strict-markers` is enabled):

| Marker | Purpose |
| --- | --- |
| `slow` | Multi-day / walk-forward tests taking several seconds. |
| `thread` | Tests spawning worker threads, `ThreadPoolExecutor`, or `asyncio.to_thread` (exclude via `-m "not thread"` in thread-restricted sandboxes). |
| `loopback` | Opts out of the network guard for `127.0.0.1` / `::1` only (e.g. `test_schwab_callback.py`); external hosts stay blocked. |
| `live` | Read-only live brokerage/API checks. Skipped by default unless `--run-live` or `-m live` is passed. |
| `timeout(seconds)` | Overrides the per-test watchdog timeout for a single test. |

## Shared Fixtures and Isolation Guards (`conftest.py`)

- `temp_db` / `temp_bars_db`: fresh SQLite database initialized in WAL mode via `backend.database` inside `tmp_path`.
- `fake_clock`: deterministic UTC/epoch/monotonic clock (`now`, `epoch`, `ms()`, `advance(...)`, `set(...)`, `await sleep(...)`).
- `mock_transport`: factory wrapping `httpx2.MockTransport` with path / `(method, path)` routing, request recording, sync and async clients, and automatic teardown cleanup.
- **Network guard (autouse):** fails any non-`live` test attempting a real socket `connect`, `connect_ex`, `bind`, `sendto`, or `create_connection` (`NetworkBlockedError`). Use `mock_transport` or `@pytest.mark.loopback`.
- **Real-data guard (autouse):** redirects `INVEST_OBSERVATIONS_DB`, `SCHWAB_TOKEN_PATH`, and `INVEST_LIVE_FEED=0` to `tmp_path` and raises `RealDataAccessError` if a non-`live` test tries to open or connect to files under real `backend/data/`.
- **Asyncio mode:** `asyncio_mode = auto` lets plain `async def test_*` functions run without `@pytest.mark.asyncio`, while all existing `unittest.IsolatedAsyncioTestCase` classes continue to pass under both `pytest` and `unittest`.

## Coverage Targets

Branch coverage is configured in `.coveragerc` (`omit = backend/tests/*`), with `.coverage`, HTML, XML, and JSON reports written outside the repository tree under `<system-temp>/bullward-coverage/` so artifacts are never committed.

Minimum per-module branch-coverage thresholds live in `.coveragerc` under `[bullward:targets]` and are enforced by `python3 -m scripts.run_tests` so coverage can only ratchet up:

| Module | Current Branch Cover | Min Threshold |
| --- | ---: | ---: |
| `backend/risk.py` | 95.9% | 93.0% |
| `backend/option_strategy.py` | 77.5% | 75.0% |
| `backend/automation_engine.py` | 78.6% | 76.0% |
| `backend/paper_automation.py` | 72.4% | 70.0% |
| `backend/presence.py` | 92.7% | 90.0% |
| `backend/backtest.py` | 79.7% | 77.0% |

## Adding a Live-Marked Test

Live checks must be **small, read-only, never place real orders, and never print tokens or API keys**.

```python
import pytest


@pytest.mark.live
@pytest.mark.timeout(45)
async def test_live_schwab_quote_readonly() -> None:
    """Small read-only check; skipped unless --run-live or -m live is passed."""
    ...
```

Run live tests explicitly during market hours only:

```sh
PYTHONPATH=.bullward-local/python python3 -m pytest -m live --run-live -v
```

Because `conftest.py` skips `@pytest.mark.live` by default, live tests will never run during normal `pytest` or `scripts/run_tests.py` runs.
