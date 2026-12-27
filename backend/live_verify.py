"""Read-only live paper verification of the Tier 1 engines against real market data.

``python -m scripts.live_verify --symbols SPY,QQQ --minutes 45 --interval 1m --wait-for-open \
    --out .bullward-local/live/report.json``

What it does
  * Creates a disposable SQLite ledger (normal startup migrations) in ``.bullward-local/live/tmp``, funds the
    local paper book with 10,000 dollars and starts a real live paper run through
    ``paper_automation.start_automation`` (default ``ema_cross`` 9/21, small risk, news off, the default exit profile
    of the interval's horizon).
  * Feeds it with real quotes through the product's own data path: ``live_feed.make_stream_adapter("schwab")``
    (Schwab stream with the Schwab/Webull REST fallback) and ``live_feed.LiveFeed`` per symbol, exactly as
    ``main.lifespan`` / ``poll_order_quotes`` wire them, so the run exercises real feed handling, receipt stamps and
    candle building from stored observations.
  * Runs the real Tier 1 steps every ``automation_engine.PASS_SECONDS``: the local paper venue
    (``paper.process_live_account``), the entry engine (``automation_engine.EntryEngine.claim_pass``) and the exit
    engine (``paper_automation.monitor_exits``), then re-derives the trading invariants from the ledger with
    ``replay_soak.InvariantChecker`` plus live-specific checks (stale-quote entries, risk sizing formula, stop
    enforcement per symbol, closed-market entries).
  * Measures quote freshness, stream health, REST agreement, candle fidelity against Schwab minute history and the
    candle-to-decision latency, and writes a JSON report plus a Markdown summary.

Safety
  * Paper only: refuses to start when ``BULLWARD_LIVE_EXECUTION`` or ``SCHWAB_LIVE_ORDERS`` is set; every Schwab or
    Webull order/account endpoint, the Webull sandbox venue, model calls and news calls are patched to record and raise. Any recorded
    attempt fails the run. The owner's real SQLite database is never opened (guarded).
  * Tier 1 only: zero LLM calls; network use is limited to Schwab market data (stream, quotes, minute history),
    the app's normal token refresh and, only when Schwab cannot serve, the app's Webull snapshot fallback.
  * Clean shutdown on SIGINT/SIGTERM and at the hard limit (``--minutes`` plus a 2 minute grace): the run is
    stopped, open paper positions in the temporary ledger are flattened (best effort, next print), feed clients are
    closed and the report is written anyway. A second SIGINT/SIGTERM during shutdown cancels the remaining
    finalization (flatten wait, history fetch) and writes what exists (verdict ``inconclusive`` unless a failure was
    already recorded).
  * One Schwab streamer login at a time: the tool opens its own Schwab stream and runs the token refresher, so a
    running app backend that also streams would be kicked (or kick the tool) and both would race on
    ``schwab-token.json``. At startup the tool probes ``http://127.0.0.1:8001`` and ``:8000`` ``/api/health``
    (``--app-url`` to change, ``--no-app-check`` to skip) and refuses with exit 2 when a backend answers: stop the
    backend, or restart it with ``INVEST_SCHWAB_STREAM=0``, then rerun. ``--allow-app-running`` overrides (with a
    warning). Fixture runs never touch Schwab and skip the probe.
  * Secrets: tokens, keys, ``Authorization`` / bearer values and long token-like strings are redacted from finding
    messages, stdout, the tool's log output (including tracebacks) and both report files.

Verdicts (``report["verdict"]`` and the exit code)
  * ``pass`` (exit 0): everything was exercised and nothing needs attention.
  * ``pass_with_notes`` (exit 0): exercised, with warnings an operator should read.
  * ``fail`` (exit 1): an invariant violation, an order attempt, an unhandled exception, candles outside tolerance,
    or an open-market run that did not exercise the plumbing (a symbol without quotes, the stream never connected or
    still failing at the end, no candle compared over a window with a full minute, a history error, no candle
    claimed over three minutes or more).
  * ``inconclusive`` (exit 2): a closed-market rehearsal in which the feed never connected or no quote arrived, or a
    run aborted by a second signal during shutdown. Nothing conclusive was verified.
"""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import traceback
from typing import Awaitable, Callable
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from . import ai_router, automation_engine, decisions, exits, live_feed, news, option_chain, paper, paper_automation, risk
from . import schwab, venues, webull
from .observations import DEFAULT_DB_PATH, SOURCE, initialize_database
from .replay_soak import FRESH_MS, InvariantChecker, PassContext
from .settings import file_setting, setting
from .timeframes import INTERVAL_MINUTES, trading_bounds

log = logging.getLogger("bullward.live_verify")

VERSION = "live-verify-1"
ET = ZoneInfo("America/New_York")
REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_DATA_DIR = (REPO_ROOT / "backend" / "data").resolve()
STARTING_CASH = Decimal("10000")
BOOK = paper.LIVE_BOOK
EXIT_PASS, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
EXIT_INCONCLUSIVE = 2
VERDICTS = ("pass", "pass_with_notes", "fail", "inconclusive")
VERDICT_EXIT = {"pass": EXIT_PASS, "pass_with_notes": EXIT_PASS, "fail": EXIT_FAIL,
                "inconclusive": EXIT_INCONCLUSIVE}
SEVERITIES = ("fail", "inconclusive", "warn", "info")
APP_URLS = ("http://127.0.0.1:8001", "http://127.0.0.1:8000")
APP_PROBE_TIMEOUT = 0.75
APP_RUNNING_MESSAGE = ("Stop the backend, or restart it with INVEST_SCHWAB_STREAM=0, then rerun. Pass "
                       "--allow-app-running to override.")
GRACE_SECONDS = 120.0
OPEN_DELAY = timedelta(minutes=1)              # --wait-for-open starts at 09:31 ET
STALE_CODES = frozenset({"stale_quote", "stale_receipt", "delayed_feed", "delayed_quote", "missing_quote_time",
                         "quote_time_in_future"})
GAP_WARN_SECONDS = 30.0
REST_DISAGREE_BP = 5.0
REST_SYNC_MS = 2_000
MAX_EVENTS = 2_000                              # bounded decision / event logs
MAX_SAMPLES = 200_000                           # bounded metric samples per series
SECRET_NAMES = ("SCHWAB_CLIENT_ID", "SCHWAB_CLIENT_SECRET", "SCHWAB_ACCOUNT_HASH", "WEBULL_API_KEY",
                "WEBULL_API_SECRET", "WEBULL_ACCESS_TOKEN", "WEBULL_PAPER_API_KEY", "WEBULL_PAPER_API_SECRET",
                "WEBULL_PAPER_ACCESS_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                "MASSIVE_API_KEY", "NEWS_API_KEY")
VERSIONED_MODULES = ("automation_engine", "paper_automation", "paper", "exits", "risk", "live_feed", "schwab_stream",
                     "schwab", "webull", "replay_soak", "live_verify")


class EnvironmentProblem(Exception):
    """Usage or environment error (exit code 2): market closed without a flag, missing authorization, live orders
    enabled."""


# --- Config ------------------------------------------------------------------------------------------------

@dataclass
class VerifyConfig:
    symbols: tuple[str, ...]
    minutes: float = 45.0
    interval: str = "1m"
    horizon: str | None = None                  # default: exits.horizon_for_interval(interval)
    strategy: str = "ema_cross"
    short: int = 9
    long: int = 21
    risk_pct: float = 0.0025                    # small risk: 0.25 % of equity per trade
    wait_for_open: bool = False
    allow_closed: bool = False
    out: Path = Path(".bullward-local/live/report.json")
    fixture: Path | None = None
    pass_seconds: float = automation_engine.PASS_SECONDS
    rest_compare_seconds: float = 30.0
    price_tol_bp: float = 3.0                   # candle OHLC tolerance: max(abs, bp of price)
    price_tol_abs: float = 0.03
    volume_tol_pct: float = 0.25
    max_mismatch_frac: float = 0.10             # fail when more compared bars than this disagree
    max_missing_frac: float = 0.20              # fail when more history bars than this have no live candle
    gross_tol_mult: float = 10.0                # any bar off by more than this many tolerances fails
    grace_seconds: float = GRACE_SECONDS
    flatten_wait_seconds: float = 30.0
    keep_db: bool = False
    tmp_root: Path | None = None
    app_urls: tuple[str, ...] = APP_URLS
    app_check: bool = True
    allow_app_running: bool = False

    def __post_init__(self):
        self.symbols = tuple(dict.fromkeys(s.strip().upper() for s in self.symbols if s.strip()))
        if not self.symbols:
            raise EnvironmentProblem("Give at least one symbol.")
        if self.interval not in automation_engine.SUPPORTED_INTERVALS:
            raise EnvironmentProblem(f"--interval must be one of {', '.join(automation_engine.SUPPORTED_INTERVALS)}.")
        natural = exits.horizon_for_interval(self.interval)
        self.horizon = self.horizon or natural
        if self.horizon not in exits.HORIZON_INTERVALS or self.interval not in exits.HORIZON_INTERVALS[self.horizon]:
            raise EnvironmentProblem(
                f"A {self.horizon} exit profile runs on {' or '.join(exits.HORIZON_INTERVALS.get(self.horizon, ()))} "
                f"candles (start_automation rule); {self.interval} uses the {natural} profile.")
        if self.horizon == "swing":
            raise EnvironmentProblem("Swing runs hold overnight; live verification uses intraday horizons only.")
        if not 0 < self.minutes <= 400:
            raise EnvironmentProblem("--minutes must be between 0 and 400.")
        if self.short >= self.long:
            raise EnvironmentProblem("--short must be smaller than --long.")
        if self.pass_seconds <= 0:
            raise EnvironmentProblem("The pass interval must be positive.")

    @property
    def mode(self) -> str:
        return "fixture" if self.fixture else "live"

    def risk_overrides(self) -> dict:
        return paper_automation.validate_overrides({"risk_pct": self.risk_pct})

    def to_dict(self) -> dict:
        data = asdict(self)
        data.update(symbols=list(self.symbols), out=str(self.out), fixture=str(self.fixture) if self.fixture else None,
                    tmp_root=str(self.tmp_root) if self.tmp_root else None, mode=self.mode,
                    app_urls=list(self.app_urls))
        return data


# --- Small helpers ------------------------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).isoformat(timespec="milliseconds")


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def percentiles(values, points=(50, 95)) -> dict:
    """Nearest-rank percentiles plus count/max/min. Empty input -> counts only."""
    data = sorted(v for v in values if v is not None and math.isfinite(v))
    out = {"count": len(data)}
    if not data:
        return out
    for p in points:
        rank = max(1, math.ceil(p / 100 * len(data)))
        out[f"p{p}"] = round(data[rank - 1], 3)
    out.update(max=round(data[-1], 3), min=round(data[0], 3))
    return out


class Bounded:
    """Append-only list with a cap; counts what it dropped."""

    def __init__(self, cap: int = MAX_EVENTS):
        self.items: deque = deque(maxlen=cap)
        self.total = 0

    def add(self, item):
        self.total += 1
        self.items.append(item)

    def to_list(self) -> list:
        return list(self.items)

    @property
    def dropped(self) -> int:
        return self.total - len(self.items)


def _file_hash(name: str) -> str | None:
    try:
        return hashlib.sha256((Path(__file__).parent / f"{name}.py").read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def engine_versions() -> dict:
    head = None
    with suppress(Exception):
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, capture_output=True,
                                text=True, timeout=3, check=False)
        head = result.stdout.strip() or None
    dirty = None
    with suppress(Exception):
        result = subprocess.run(["git", "status", "--porcelain", "--", "backend"], cwd=REPO_ROOT, capture_output=True,
                                text=True, timeout=3, check=False)
        dirty = bool(result.stdout.strip())
    return {"tool": VERSION, "git_head": head, "backend_dirty": dirty, "strategy_id": paper_automation.STRATEGY_ID,
            "entry_pass_seconds": automation_engine.PASS_SECONDS,
            "exit_quote_max_age_ms": paper_automation.EXIT_QUOTE_MAX_AGE_MS,
            "stock_quote_age_gate_ms": risk.STOCK_LIMITS.max_quote_age_ms,
            "modules": {name: _file_hash(name) for name in VERSIONED_MODULES}}


def secret_values() -> list[str]:
    """Values that must never appear in the report: configured keys and the Schwab token record."""
    values = []
    for name in SECRET_NAMES:
        with suppress(Exception):
            value = setting(name)
            if value and len(value) >= 6:
                values.append(value)
    with suppress(Exception):
        values.extend(v for v in schwab.get_client()._secrets() if v and len(v) >= 6)
    return sorted(set(values), key=len, reverse=True)


_KEYWORD_SECRET = re.compile(
    r"(?i)\b(bearer)(\s+)[A-Za-z0-9._~+/=@-]{8,}"
    r"|\b(authorization|access_token|refresh_token|id_token|client_secret|api[_-]?key|api[_-]?secret|token)"
    r"(\"?\s*[:=]\s*\"?)(?!\[redacted\])(?:bearer\s+)?[^\s\"',;}]{4,}")
_LONG_TOKEN = re.compile(r"(?<![A-Za-z0-9+/=_.@-])[A-Za-z0-9+/=_.@-]{40,}(?![A-Za-z0-9+/=_.@-])")


def _keyword_sub(match: re.Match) -> str:
    if match.group(1):
        return f"{match.group(1)}{match.group(2)}[redacted]"
    return f"{match.group(3)}{match.group(4)}[redacted]"


def _long_sub(match: re.Match) -> str:
    text = match.group(0)
    # Token-like: mixed case and digits, not a filesystem path.
    if text.startswith("/") or "//" in text or not (re.search(r"[a-z]", text) and re.search(r"[A-Z]", text)
                                                     and re.search(r"[0-9]", text)):
        return text
    return "[redacted]"


def redact(text: str, secrets: list[str], *, aggressive: bool = False) -> str:
    """Replace known secret values and keyword-tagged credentials (bearer, Authorization, access/refresh tokens,
    client secret, API keys). ``aggressive`` also removes long token-like strings (finding messages, logs, stdout);
    the full JSON report skips that rule so paths and identifiers survive."""
    for value in secrets:
        if value:
            text = text.replace(value, "[redacted]")
    text = _KEYWORD_SECRET.sub(_keyword_sub, text)
    if aggressive:
        text = _LONG_TOKEN.sub(_long_sub, text)
    return text


class SecretCache:
    """``secret_values()`` refreshed at most every few seconds (token values rotate during a run)."""

    def __init__(self, ttl: float = 5.0):
        self.ttl = ttl
        self._values: list[str] = []
        self._at = -math.inf
        self._lock = threading.Lock()

    def values(self) -> list[str]:
        with self._lock:
            if time.monotonic() - self._at > self.ttl:
                with suppress(Exception):
                    self._values = secret_values()
                self._at = time.monotonic()
            return list(self._values)

    def redact(self, text: str) -> str:
        return redact(str(text), self.values(), aggressive=True)


class RedactingFilter(logging.Filter):
    """Handler filter: renders the record (message and traceback) once and stores the redacted text, so every
    handler (stderr, log capture) prints the redacted version."""

    def __init__(self, cache: SecretCache):
        super().__init__()
        self.cache = cache

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_live_verify_redacted", False):
            return True
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg, record.args = self.cache.redact(message), None
        if record.exc_info:
            text = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = self.cache.redact(text.rstrip("\n"))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.cache.redact(record.exc_text)
        if record.stack_info:
            record.stack_info = self.cache.redact(record.stack_info)
        record._live_verify_redacted = True
        return True


@contextmanager
def redacted_logging(cache: SecretCache):
    """Attach the redacting filter to every root handler (stderr from basicConfig, pytest's capture) for the run."""
    handlers = list(logging.getLogger().handlers)
    filt = RedactingFilter(cache)
    for handler in handlers:
        handler.addFilter(filt)
    try:
        yield filt
    finally:
        for handler in handlers:
            handler.removeFilter(filt)


# --- Running app backend (one Schwab streamer login at a time) ---------------------------------------------

def app_health(url: str, timeout: float = APP_PROBE_TIMEOUT) -> bool:
    """True when a Bullward backend answers GET <url>/api/health (local, short timeout, never raises)."""
    try:
        import httpx2
        with httpx2.Client(timeout=timeout) as client:
            response = client.get(url.rstrip("/") + "/api/health")
        return response.status_code == 200
    except Exception:
        return False


def check_app(config: VerifyConfig, probe: Callable[[str], bool] | None = None) -> str | None:
    """Refuse (EnvironmentProblem) when a local app backend answers, unless --allow-app-running. Returns the URL of a
    running backend that was allowed (for a warning), else None. Fixture runs never touch Schwab: skipped."""
    if config.fixture is not None or not config.app_check:
        return None
    probe = probe or app_health
    running = next((url for url in config.app_urls if probe(url)), None)
    if running is None:
        return None
    if config.allow_app_running:
        return running
    raise EnvironmentProblem(f"A Bullward backend is running at {running}. The tool opens its own Schwab stream login "
                             "and token refresher, which would kick the app's stream and race on schwab-token.json. "
                             + APP_RUNNING_MESSAGE)


# --- Market clock -------------------------------------------------------------------------------------------

def session_today(now: datetime) -> tuple[datetime, datetime] | None:
    """Regular-session (open, close) in UTC for ``now``'s ET date, from the code base's exchange calendar."""
    return trading_bounds(now.astimezone(UTC), "RTH")


def market_open(now: datetime) -> bool:
    bounds = session_today(now)
    return bool(bounds and bounds[0] <= now < bounds[1])


def plan_start(config: VerifyConfig, now: datetime) -> tuple[datetime, bool]:
    """(window start, market expected open). Raises EnvironmentProblem for a closed market without a flag."""
    bounds = session_today(now)
    if config.wait_for_open and bounds and now < bounds[1] - OPEN_DELAY:
        return max(now, bounds[0] + OPEN_DELAY), True
    if market_open(now):
        return now, True
    if config.allow_closed:
        return now, False
    day = now.astimezone(ET).strftime("%A %Y-%m-%d")
    if config.wait_for_open:
        raise EnvironmentProblem(f"The market is closed for the rest of {day} ET (exchange calendar); nothing to "
                                 "wait for. Use --allow-closed for a closed-market rehearsal.")
    raise EnvironmentProblem(f"The market is closed now ({day}, {now.astimezone(ET):%H:%M} ET). Use --wait-for-open "
                             "on a trading day or --allow-closed for a closed-market rehearsal.")


def preflight(config: VerifyConfig) -> None:
    """Environment refusals (exit 2). Never reads or prints a token value."""
    # Live execution reads its flag from .env alone, so an empty process value must not hide it here.
    if os.environ.get("BULLWARD_LIVE_EXECUTION", "").strip() or file_setting("BULLWARD_LIVE_EXECUTION"):
        raise EnvironmentProblem("BULLWARD_LIVE_EXECUTION is set. Live verification is paper only; unset it and retry.")
    if os.environ.get("SCHWAB_LIVE_ORDERS", "").strip() or setting("SCHWAB_LIVE_ORDERS"):
        raise EnvironmentProblem("SCHWAB_LIVE_ORDERS is set. Live verification is paper only; unset it and retry.")
    if config.fixture is not None:
        if not Path(config.fixture).is_file():
            raise EnvironmentProblem(f"Fixture not found: {config.fixture}.")
        return
    if not schwab.configured():
        raise EnvironmentProblem("Schwab is not configured (SCHWAB_CLIENT_ID / SCHWAB_CLIENT_SECRET); live quotes "
                                 "need an authorized Schwab login.")
    state = schwab.get_client().state()
    if state not in ("ok", "expiring"):
        raise EnvironmentProblem(f"Schwab is not authorized (state {state}). Log in through the app first.")


# --- Feeds --------------------------------------------------------------------------------------------------

class CountingTransport:
    """Wraps a stream transport to count connects (reconnects = connects - 1) and failures. Delegates the rest."""

    def __init__(self, inner):
        self.inner = inner
        self.connects = 0
        self.connect_failures = 0
        self.failures_since_success = 0         # connect failures after the last successful connect
        self.disconnects = 0

    async def connect(self):
        try:
            await self.inner.connect()
        except Exception:
            self.connect_failures += 1
            self.failures_since_success += 1
            raise
        self.connects += 1
        self.failures_since_success = 0

    async def disconnect(self):
        self.disconnects += 1
        await self.inner.disconnect()

    async def subscribe(self, symbols):
        await self.inner.subscribe(symbols)

    async def unsubscribe(self, symbols):
        await self.inner.unsubscribe(symbols)

    async def receive(self, timeout):
        return await self.inner.receive(timeout)


class FeedSet:
    """The product's LiveFeed wiring for the verified symbols: one feed drives the shared stream adapter, the
    others subscribe to it (main.chart_feed shared=True). Without a stream every feed polls (product fallback)."""

    def __init__(self, db_path: Path, symbols, adapter, venue: str | None, stream_ok=None,
                 history: Callable[[str, int, int], Awaitable[list]] | None = None,
                 rest: Callable[[tuple], Awaitable[dict]] | None = None, closers=(), stream_wanted: bool | None = None):
        self.db_path = db_path
        # A stream was wanted (live Schwab runs always): its absence or failure to connect is a finding.
        self.stream_wanted = adapter is not None if stream_wanted is None else stream_wanted
        self.symbols = tuple(symbols)
        self.adapter = adapter
        self.venue = venue
        self.history = history
        self.rest = rest
        self.closers = list(closers)
        self.counter: CountingTransport | None = None
        if adapter is not None:
            self.counter = CountingTransport(adapter.transport)
            adapter.transport = self.counter
        self.feeds = []
        for index, symbol in enumerate(self.symbols):
            if adapter is None:
                self.feeds.append(live_feed.LiveFeed(db_path, symbol))
            else:
                self.feeds.append(live_feed.LiveFeed(db_path, symbol, stream=adapter, stream_venue=venue,
                                                     stream_ok=stream_ok, shared=index > 0))
        self.tasks: list[asyncio.Task] = []
        self.mode_seconds: Counter = Counter()
        self.mode_changes = 0
        self._last_mode = None
        self._last_sample = None
        self.fallback_reasons: Counter = Counter()

    async def start(self):
        # The first feed creates the adapter's run task; shared feeds only subscribe.
        for feed in self.feeds:
            self.tasks.append(asyncio.create_task(feed.run(), name=f"live-verify-feed-{feed.symbol}"))
            await asyncio.sleep(0)

    def sample(self):
        now = time.monotonic()
        mode = self.adapter.mode if self.adapter is not None else "polling"
        if self._last_sample is not None and self._last_mode is not None:
            self.mode_seconds[self._last_mode] += now - self._last_sample
        if self._last_mode is not None and mode != self._last_mode:
            self.mode_changes += 1
        self._last_mode, self._last_sample = mode, now
        for feed in self.feeds:
            if feed.fallback_reason:
                self.fallback_reasons[feed.fallback_reason] += 1

    def status(self) -> dict:
        transport = getattr(self.counter, "inner", None) if self.counter else None
        inner = getattr(transport, "transport", transport)        # L1StreamShim -> SchwabStreamTransport
        logins = None
        with suppress(Exception):
            logins = inner.status().get("logins")
        connects = self.counter.connects if self.counter else 0
        return {
            "venue": self.venue, "stream": self.adapter is not None, "stream_wanted": self.stream_wanted,
            "mode_seconds": {k: round(v, 1) for k, v in self.mode_seconds.items()},
            "mode_changes": self.mode_changes, "connects": connects, "reconnects": max(0, connects - 1),
            "connect_failures": self.counter.connect_failures if self.counter else 0,
            "connect_failures_since_success": self.counter.failures_since_success if self.counter else 0,
            "streamer_logins": logins, "fallback_reasons": dict(self.fallback_reasons),
            "feeds": {feed.symbol: {"status": feed.status, "provider": feed.provider} for feed in self.feeds},
        }

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    async def close(self):
        for closer in self.closers:
            with suppress(Exception):
                await closer()


async def schwab_feedset(db_path: Path, symbols) -> FeedSet:
    """Real Schwab data through the app's own path (main.lifespan wiring)."""
    from . import data_source
    adapter = await live_feed.make_stream_adapter("schwab")
    stop = asyncio.Event()
    keeper = asyncio.create_task(schwab.get_client().keep_fresh(stop), name="live-verify-schwab-keep-fresh")
    data_source.get_resolver().bind_loop(asyncio.get_running_loop())

    async def history(symbol, start_ms, end_ms):
        return await schwab.get_client().price_history(symbol, frequency_type="minute", frequency=1,
                                                       start_ms=start_ms, end_ms=end_ms)

    async def rest(symbols_):
        return await schwab.get_client().quotes(list(symbols_))

    async def close():
        stop.set()
        keeper.cancel()
        await asyncio.gather(keeper, return_exceptions=True)
        data_source.get_resolver().bind_loop(None)
        await schwab.get_client().aclose()

    return FeedSet(db_path, symbols, adapter, "schwab" if adapter is not None else None,
                   stream_ok=live_feed.schwab_stream_ok, history=history, rest=rest, closers=[close],
                   stream_wanted=True)


class FixtureTransport:
    """Deterministic stream transport for tests and rehearsals: replays fixture quotes in wall time relative to the
    first connect, stamping quote/trade times as ``now - age_ms`` and receipt as ``now``. A quote entry with
    ``"disconnect": true`` raises once (a feed hiccup)."""

    def __init__(self, quotes: list[dict]):
        self.quotes = sorted(quotes, key=lambda q: float(q.get("at_s", 0)))
        self.index = 0
        self.t0: float | None = None
        self.symbols: set[str] = set()

    async def connect(self):
        if self.t0 is None:
            self.t0 = time.monotonic()

    async def disconnect(self):
        return None

    async def subscribe(self, symbols):
        self.symbols.update(symbols)

    async def unsubscribe(self, symbols):
        self.symbols.difference_update(symbols)

    async def receive(self, timeout):
        if self.index >= len(self.quotes):
            await asyncio.sleep(timeout)
            raise TimeoutError
        quote = self.quotes[self.index]
        delay = self.t0 + float(quote.get("at_s", 0)) - time.monotonic()
        if delay > timeout:
            await asyncio.sleep(timeout)
            raise TimeoutError
        await asyncio.sleep(max(0.0, delay))
        self.index += 1
        if quote.get("disconnect"):
            raise ConnectionError("fixture disconnect")
        now_ms = int(time.time() * 1000)
        age = int(quote.get("age_ms", 0))
        message = {"symbol": quote["symbol"], "last": quote["last"], "bid": quote.get("bid"), "ask": quote.get("ask"),
                   "bid_size": quote.get("bid_size"), "ask_size": quote.get("ask_size"),
                   "quote_time_ms": now_ms - age, "trade_time_ms": now_ms - int(quote.get("trade_age_ms", age)),
                   "recv_ts_ms": now_ms, "delayed": bool(quote.get("delayed", False))}
        if quote.get("volume") is not None:
            message["volume"] = int(quote["volume"])
        return message


def fixture_feedset(db_path: Path, symbols, fixture: dict) -> FeedSet:
    async def no_fallback(_symbols):
        return {}

    transport = FixtureTransport([q for q in fixture.get("quotes", []) if q.get("disconnect") or
                                  q.get("symbol") in symbols])
    adapter = webull.WebullStreamAdapter(live_feed.L1StreamShim(transport), fallback=no_fallback, max_backoff=1.0)
    history_bars = fixture.get("history") or {}
    rest_quotes = fixture.get("rest")

    async def history(symbol, start_ms, end_ms):
        return [bar for bar in schwab.normalize_price_history(history_bars.get(symbol, []))
                if start_ms <= bar["datetime"] < end_ms]

    async def rest(symbols_):
        now_ms = int(time.time() * 1000)
        return {s: dict(q, quote_time_ms=now_ms - int(q.get("age_ms", 0)))
                for s, q in (rest_quotes or {}).items() if s in symbols_}

    return FeedSet(db_path, symbols, adapter, "fixture", history=history, rest=rest if rest_quotes else None)


# --- Guards -------------------------------------------------------------------------------------------------

class Guards:
    """Patches that make order routing, model and news calls impossible and record any attempt, plus a guard that
    refuses to open the owner's real database. Network market data stays allowed."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.order_attempts: list[str] = []
        self.forbidden_calls: list[str] = []
        self.real_db_attempts: list[str] = []
        self._lock = threading.Lock()

    def _record(self, bucket: list, label: str):
        with self._lock:
            if len(bucket) < 200:
                bucket.append(label)

    def stack(self, env: dict | None = None) -> ExitStack:
        stack = ExitStack()

        def order(label):
            def blocked(*_args, **_kwargs):
                self._record(self.order_attempts, label)
                raise PermissionError(f"live_verify: {label} is blocked (paper only)")
            return blocked

        def forbid(label):
            def blocked(*_args, **_kwargs):
                self._record(self.forbidden_calls, label)
                raise PermissionError(f"live_verify: {label} is not allowed in the Tier 1 hot path")
            return blocked

        def forbid_async(label):
            async def blocked(*_args, **_kwargs):
                self._record(self.forbidden_calls, label)
                raise PermissionError(f"live_verify: {label} is not allowed in the Tier 1 hot path")
            return blocked

        # Orders and broker accounts.
        stack.enter_context(patch.object(venues, "submit", order("venues.submit (Webull sandbox order)")))
        stack.enter_context(patch.object(venues, "sandbox", order("venues.sandbox (Webull sandbox trading API)")))
        # Every Schwab order send (and any other write) goes through SchwabClient.request with a non-GET method;
        # account endpoints are refused even for GET. Market data, quotes, history and userPreference stay GET.
        real_request = schwab.SchwabClient.request
        guards = self

        async def request(client, method, path, *args, **kwargs):
            if str(method).upper() != "GET" or "/orders" in str(path) or "/accounts" in str(path):
                guards._record(guards.order_attempts, f"SchwabClient.request {str(method).upper()} {str(path)[:60]}")
                raise PermissionError("live_verify: Schwab trading endpoints are blocked (paper only)")
            return await real_request(client, method, path, *args, **kwargs)

        stack.enter_context(patch.object(schwab.SchwabClient, "request", request))
        real_market = webull._market_request_in_pool

        async def market(path, params, body=None, *, paper=False):
            if "/trading/" in str(path) or "order" in str(path).lower():
                guards._record(guards.order_attempts, f"webull {str(path)[:60]}")
                raise PermissionError("live_verify: Webull trading endpoints are blocked (paper only)")
            return await real_market(path, params, body, paper=paper)

        stack.enter_context(patch.object(webull, "_market_request_in_pool", market))
        # Model and news calls (Tier 2) never run here.
        for module in (decisions, paper_automation, automation_engine):
            if hasattr(module, "request_decision"):
                stack.enter_context(patch.object(module, "request_decision",
                                                 forbid(f"{module.__name__}.request_decision (model)")))
        for name in ("_get_sync_client", "_get_async_client", "_get_openai_sync_client", "_get_openai_async_client"):
            if hasattr(news, name):
                stack.enter_context(patch.object(news, name, forbid(f"news.{name} (news/model network)")))
        # Routed Tier-2 models (DeepSeek and OpenAI through ai_router) never run here either.
        stack.enter_context(patch.object(ai_router, "client", forbid("ai_router.client (model network)")))
        stack.enter_context(patch.object(ai_router, "health", forbid_async("ai_router.health (provider network)")))
        stack.enter_context(patch.object(option_chain, "quotes", forbid("option_chain.quotes (option network)")))
        stack.enter_context(patch.object(paper_automation, "analyze_candle_async",
                                         forbid_async("paper_automation.analyze_candle_async (model)")))
        # The owner's database (and anything else in backend/data) is never opened, however it is named.
        real_connect = sqlite3.connect

        def connect(database, *args, **kwargs):
            target = sqlite_target(database)
            if target is not None and is_real_data(target):
                guards._record(guards.real_db_attempts, f"sqlite3.connect({target.name} in backend/data)")
                raise PermissionError("live_verify: the real database is off limits")
            return real_connect(database, *args, **kwargs)

        stack.enter_context(patch.object(sqlite3, "connect", connect))
        stack.enter_context(patch.dict(os.environ, env or {}))
        return stack


def sqlite_target(database) -> Path | None:
    """The file a ``sqlite3.connect`` argument opens, resolved (relative paths against the working directory,
    ``file:`` URIs by their path part, whether or not ``uri=True`` is passed), or None for in-memory databases."""
    if isinstance(database, bytes):
        text = os.fsdecode(database)
    elif isinstance(database, (str, os.PathLike)):
        text = os.fspath(database)
    else:
        text = str(database)
    if text in ("", ":memory:"):
        return None
    if text.startswith("file:"):
        parts = urlsplit(text)
        mode = (parse_qs(parts.query).get("mode") or [""])[-1]
        path = unquote(parts.path)
        if mode == "memory" or path in ("", ":memory:"):
            return None
        return Path(path).resolve()
    return Path(text).resolve()


def is_real_data(target: Path) -> bool:
    """True for the real observation database (or its -wal/-shm/-journal sidecars) and anything under backend/data."""
    real = DEFAULT_DB_PATH.resolve()
    return target == real or target.name.startswith(real.name) and target.parent == real.parent or \
        target == REAL_DATA_DIR or REAL_DATA_DIR in target.parents


# --- Live invariant audit -----------------------------------------------------------------------------------

def _rows(connection, sql, params=()):
    return [dict(row) for row in connection.execute(sql, params)]


class LiveAudit(InvariantChecker):
    """``replay_soak.InvariantChecker`` driven by wall-clock passes over a live ledger, plus live-only checks.

    The replay checker takes one trigger print for its single scenario symbol; live runs trade several symbols, so it
    is called with ``trigger=None`` (its single-symbol ``stop_enforced`` and gap bookkeeping stay idle) and this
    class re-checks stop enforcement per symbol. A stop breach must persist over two consecutive passes before it is
    a failure: the feed writes concurrently with the engine, so one pass can see a print the exit engine has not
    evaluated yet."""

    LIVE = ("no_real_orders", "no_entry_on_stale_quote", "sizing_formula", "stop_enforced_live",
            "no_entry_while_closed")
    NAMES = InvariantChecker.NAMES + LIVE

    def __init__(self, db_path: Path, initial_cash: Decimal = STARTING_CASH, *, expect_closed: bool = False,
                 order_attempts: list | None = None):
        super().__init__(db_path, initial_cash)
        self.expect_closed = expect_closed
        self.order_attempts = order_attempts if order_attempts is not None else []
        self.audited_buys: set[int] = set()
        self.stale_checked: set[int] = set()
        self.final = False                      # last pass: pending orders count as entered
        self.stale_rejected: list[int] = []     # stale-quote buys the venue rejected (expired): not entries
        self.breach_streak: dict[str, int] = {}
        self.transient_breaches = 0
        self.entries: list[dict] = []           # per buy order: quote age at submission, sizing check
        self.stale_entry_note_ms = risk.STOCK_LIMITS.max_quote_age_ms

    MAX_FAILURES = 500

    def _fail(self, name: str, detail: str, step: str):
        """Bounded and de-duplicated by (name, detail): a persistent problem is reported once, at its first pass."""
        if len(self.failures) >= self.MAX_FAILURES or any(
                f.name == name and f.detail == detail for f in self.failures):
            return
        super()._fail(name, detail, step)

    def _quote_at(self, connection, symbol: str, moment: datetime) -> dict | None:
        row = connection.execute(
            """SELECT source_time_ms, received_at_utc, source_message_json FROM observations
               WHERE ticker=? AND source=? AND received_at_utc<=? ORDER BY source_time_ms DESC, id DESC LIMIT 1""",
            (symbol, SOURCE, moment.astimezone(UTC).isoformat(timespec="microseconds"))).fetchone()
        if not row:
            return None
        message = json.loads(row[2])
        return {"source_time_ms": row[0], "received_at": row[1], "price": message.get("price"),
                "delayed": bool(message.get("delayed")), "quote_time_ms": message.get("quote_time_ms"),
                "provider": message.get("provider")}

    @staticmethod
    def sizing_problem(sizing: dict, order_quantity: int | None) -> str | None:
        """Independent restatement of risk.size_entry: floor((E*R)/((S+slip)*M)) and its caps."""
        try:
            equity, risk_pct = Decimal(str(sizing["equity"])), Decimal(str(sizing["risk_pct"]))
            stop, slip = Decimal(str(sizing["stop_distance"])), Decimal(str(sizing.get("slippage") or 0))
            mult = Decimal(str(sizing["multiplier"]))
        except (KeyError, TypeError, ArithmeticError, ValueError):
            return "sizing record lacks equity/risk_pct/stop_distance/multiplier"
        if equity <= 0 or risk_pct <= 0 or stop <= 0 or mult <= 0:
            return f"invalid sizing inputs E={equity} R={risk_pct} S={stop} M={mult}"
        expected = int(((equity * risk_pct) / ((stop + slip) * mult)).to_integral_value(rounding=ROUND_FLOOR))
        if int(sizing.get("risk_quantity", -1)) != expected:
            return (f"risk quantity {sizing.get('risk_quantity')} != floor(({equity}*{risk_pct})/(({stop}+{slip})*"
                    f"{mult})) = {expected}")
        caps = [expected] + [int(sizing[k]) for k in ("cash_quantity", "notional_quantity")
                             if sizing.get(k) is not None]
        if int(sizing["quantity"]) != max(0, min(caps)):
            return f"quantity {sizing['quantity']} != min(risk, cash, notional caps) {min(caps)}"
        if order_quantity is not None and int(order_quantity) != int(sizing["quantity"]):
            return f"order quantity {order_quantity} != sized quantity {sizing['quantity']}"
        at_risk = (stop + slip) * mult * int(sizing["quantity"])
        if at_risk > equity * risk_pct + Decimal("0.01"):
            return f"dollars at risk {at_risk} exceed the budget {equity * risk_pct}"
        return None

    def check(self, ctx: PassContext):
        data = super().check(ctx)
        step, now = ctx.step, ctx.now
        self._result("no_real_orders", [f"order attempt: {a}" for a in self.order_attempts], step)
        stale, sizing_problems, closed_entries = [], [], []
        positions = data["positions"]
        with closing(sqlite3.connect(self.db_path)) as connection:
            for order in data["orders"]:
                if order["side"] != "buy":
                    continue
                submitted = datetime.fromisoformat(order["submitted_at"])
                if order["id"] not in self.stale_checked and (order["status"] != "pending" or self.final):
                    # Judged once the order resolves: a stale-quote buy the venue rejected (decision expired) never
                    # entered; a filled (or, at the end, still pending) one did.
                    self.stale_checked.add(order["id"])
                    quote = self._quote_at(connection, order["symbol"], submitted)
                    age = None if quote is None else _ms(submitted) - quote["source_time_ms"]
                    stale_quote = quote is None or quote["delayed"] or age > FRESH_MS
                    if stale_quote and order["status"] == "rejected":
                        self.stale_rejected.append(order["id"])
                    elif quote is None:
                        stale.append(f"buy order {order['id']} {order['symbol']} entered with no recorded quote")
                    elif stale_quote:
                        stale.append(f"buy order {order['id']} {order['symbol']} entered on a "
                                     f"{'delayed' if quote['delayed'] else 'stale'} quote ({round(age / 1000, 1)}s "
                                     "old)")
                if order["id"] in self.audited_buys:
                    continue
                self.audited_buys.add(order["id"])
                quote = self._quote_at(connection, order["symbol"], submitted)
                age = None if quote is None else _ms(submitted) - quote["source_time_ms"]
                position = next((p for p in positions if p["entry_order"] == order["id"]), None)
                record = {"order": order["id"], "symbol": order["symbol"], "submitted_at": order["submitted_at"],
                          "quantity": order["quantity"], "status": order["status"], "quote_age_ms": age,
                          "quote_provider": None if quote is None else quote["provider"],
                          "quote_delayed": None if quote is None else quote["delayed"],
                          "older_than_stock_gate": age is not None and age > self.stale_entry_note_ms}
                if position is not None:
                    sizing = json.loads(position["sizing"] or "{}")
                    if sizing:
                        problem = self.sizing_problem(sizing, order["quantity"])
                        record["sizing_ok"] = problem is None
                        if problem:
                            sizing_problems.append(f"buy order {order['id']}: {problem}")
                    else:
                        record["sizing_ok"] = None
                if self.expect_closed or not market_open(submitted):
                    closed_entries.append(f"buy order {order['id']} {order['symbol']} submitted at "
                                          f"{order['submitted_at']} while the regular session was closed")
                self.entries.append(record)
            # Per-symbol stop enforcement with a two-pass confirmation.
            breaches = []
            current = set()
            for p in positions:
                if p["status"] != "open" or not p["exit_state"] or p["instrument"] != "stock":
                    continue
                if p["exit_at"] and now - datetime.fromisoformat(p["exit_at"]) < timedelta(
                        seconds=paper_automation.EXIT_RETRY_SECONDS):
                    continue
                state = json.loads(p["exit_state"])["state"]
                quote = self._quote_at(connection, p["code"], now)
                if quote is None or quote["price"] is None or not p["opened_at"]:
                    continue
                fresh = abs(_ms(now) - quote["source_time_ms"]) <= FRESH_MS and \
                    quote["source_time_ms"] >= _ms(datetime.fromisoformat(p["opened_at"]))
                price = float(quote["price"])
                through = price <= float(state["stop"]) if state["side"] == "long" else price >= float(state["stop"])
                if fresh and through and state["remaining_quantity"] > 0:
                    current.add(p["id"])
                    if self.breach_streak.get(p["id"], 0) >= 1:
                        breaches.append(f"{p['id'][:8]} {p['code']} open with fresh print {price} through stop "
                                        f"{state['stop']} on two passes")
            self.transient_breaches += sum(1 for pid in self.breach_streak if pid not in current)
            self.breach_streak = {pid: self.breach_streak.get(pid, 0) + 1 for pid in current}
        self._result("no_entry_on_stale_quote", stale, step)
        self._result("sizing_formula", sizing_problems, step)
        self._result("stop_enforced_live", breaches, step)
        self._result("no_entry_while_closed", closed_entries, step)
        return data


# --- Candle fidelity ----------------------------------------------------------------------------------------

def live_minutes(db_path: Path, symbol: str, start: datetime, end: datetime) -> list[dict]:
    """Completed one-minute candles built by the entry engine's own reader (automation_engine._completed_minutes)
    for [start, end), with volume from the stream's cumulative day volume (minute deltas; None when unknown)."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        rows = automation_engine._completed_minutes(reader, symbol, start, end)
        volumes = {}
        for minute, day_volume in reader.execute(
                """SELECT source_time_ms / 60000, max(CAST(source_message_json ->> '$.day_volume' AS INTEGER))
                   FROM observations WHERE ticker=? AND source=? AND source_time_ms>=? AND source_time_ms<?
                     AND source_message_json ->> '$.day_volume' IS NOT NULL GROUP BY 1""",
                (symbol, SOURCE, _ms(start) - 60_000, _ms(end))):
            volumes[int(minute)] = day_volume
    out = []
    for item in rows:
        candle = dict(item["candle"])
        minute = int(datetime.fromisoformat(candle["timestamp"].replace("Z", "+00:00")).timestamp() // 60)
        if minute in volumes and minute - 1 in volumes and volumes[minute] >= volumes[minute - 1]:
            candle["volume"] = volumes[minute] - volumes[minute - 1]
        out.append(candle)
    return out


def compare_candles(live: list[dict], history: list[dict], *, tol_bp: float, tol_abs: float,
                    volume_tol_pct: float = 0.25, max_mismatch_frac: float = 0.10, max_missing_frac: float = 0.20,
                    gross_mult: float = 10.0) -> dict:
    """Compare live-built 1m candles with broker minute history (``schwab.normalize_price_history`` rows).

    A bar mismatches when open/close differ by more than ``max(tol_abs, tol_bp of price)``, when the live high is
    above (or the live low below) the history range by more than that, or when the live range misses the history
    extreme by more than that. ``within_tolerance`` is False when the mismatch fraction exceeds
    ``max_mismatch_frac``, when any bar is off by more than ``gross_mult`` tolerances, or when more than
    ``max_missing_frac`` of history bars have no live candle, and when no bar could be compared at all (nothing was
    verified). Volume differences are reported, never failed (the live volume is derived from cumulative day-volume
    deltas)."""
    by_minute = {}
    for candle in live:
        stamp = candle["timestamp"].replace("Z", "+00:00")
        by_minute[int(datetime.fromisoformat(stamp).timestamp() * 1000)] = candle
    hist = {int(bar["datetime"]): bar for bar in history}
    compared, mismatches, gross, volume_notes = 0, [], [], []
    for minute in sorted(set(by_minute) & set(hist)):
        lc, hc = by_minute[minute], hist[minute]
        tol = max(tol_abs, float(hc["close"]) * tol_bp / 10_000)
        diffs = {
            "open": float(lc["open"]) - float(hc["open"]),
            "close": float(lc["close"]) - float(hc["close"]),
            "high": float(lc["high"]) - float(hc["high"]),
            "low": float(lc["low"]) - float(hc["low"]),
        }
        bad = {name: round(diff, 4) for name, diff in diffs.items() if abs(diff) > tol}
        compared += 1
        when = datetime.fromtimestamp(minute / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if bad:
            entry = {"minute": when, "diffs": bad, "tolerance": round(tol, 4),
                     "live": {k: lc[k] for k in ("open", "high", "low", "close")},
                     "history": {k: hc[k] for k in ("open", "high", "low", "close")}}
            mismatches.append(entry)
            if any(abs(d) > gross_mult * tol for d in bad.values()):
                gross.append(when)
        if lc.get("volume") is not None and hc.get("volume"):
            ratio = abs(float(lc["volume"]) - float(hc["volume"])) / max(1.0, float(hc["volume"]))
            if ratio > volume_tol_pct:
                volume_notes.append({"minute": when, "live": lc["volume"], "history": hc["volume"],
                                     "diff_pct": round(ratio * 100, 1)})
    traded = [m for m, bar in hist.items() if bar.get("volume", 0) > 0]
    missing = sorted(m for m in traded if m not in by_minute)
    extra = sorted(m for m in by_minute if m not in hist)
    fmt = lambda ms: datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    mismatch_frac = len(mismatches) / compared if compared else 0.0
    missing_frac = len(missing) / len(traded) if traded else 0.0
    problems = []
    if not compared:
        problems.append(f"no bars compared ({len(by_minute)} live, {len(hist)} history)")
    if mismatch_frac > max_mismatch_frac:
        problems.append(f"{len(mismatches)}/{compared} bars outside tolerance")
    if gross:
        problems.append(f"{len(gross)} bars off by more than {gross_mult:g} tolerances")
    if missing_frac > max_missing_frac:
        problems.append(f"{len(missing)}/{len(traded)} history bars without a live candle")
    return {
        "live_bars": len(by_minute), "history_bars": len(hist), "compared": compared,
        "mismatch_count": len(mismatches), "mismatch_frac": round(mismatch_frac, 4), "mismatches": mismatches[:25],
        "gross_mismatches": gross[:25], "missing_live": [fmt(m) for m in missing][:60], "missing_count": len(missing),
        "missing_frac": round(missing_frac, 4), "extra_live": [fmt(m) for m in extra][:60],
        "volume_outside_tolerance": volume_notes[:25], "volume_compared": sum(
            1 for m in set(by_minute) & set(hist) if by_minute[m].get("volume") is not None),
        "within_tolerance": not problems, "problems": problems,
    }


# --- Quote metrics ------------------------------------------------------------------------------------------

def quote_metrics(db_path: Path, symbol: str, start: datetime, end: datetime) -> dict:
    """Freshness and continuity of the stored observations for ``symbol`` received in [start, end)."""
    latency, gaps, providers, delayed, count = deque(maxlen=MAX_SAMPLES), [], Counter(), 0, 0
    previous = None
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        for received, message in reader.execute(
                """SELECT received_at_utc, source_message_json FROM observations WHERE ticker=? AND source=?
                   AND received_at_utc>=? AND received_at_utc<? ORDER BY received_at_utc, id""",
                (symbol, SOURCE, start.isoformat(timespec="microseconds"), end.isoformat(timespec="microseconds"))):
            count += 1
            data = json.loads(message)
            providers[data.get("provider") or "unknown"] += 1
            delayed += bool(data.get("delayed"))
            recv, stamp = data.get("recv_ts_ms"), data.get("quote_time_ms")
            if isinstance(recv, (int, float)) and isinstance(stamp, (int, float)) and stamp > 0:
                latency.append(recv - stamp)
            moment = datetime.fromisoformat(received).timestamp()
            if previous is not None:
                gaps.append(moment - previous)
            previous = moment
    return {"count": count, "providers": dict(providers), "delayed": delayed,
            "recv_minus_quote_time_ms": percentiles(latency, (50, 95)),
            "update_gap_s": percentiles(gaps, (50, 95)),
            "gaps_over_5s": sum(1 for g in gaps if g > 5), "gaps_over_30s": sum(1 for g in gaps if g > GAP_WARN_SECONDS)}


# --- The verifier -------------------------------------------------------------------------------------------

@dataclass
class Finding:
    severity: str
    code: str
    message: str

    def __post_init__(self):
        if self.severity not in SEVERITIES:
            raise ValueError(f"Unknown severity {self.severity}.")


def verdict_for(findings) -> str:
    """fail > inconclusive > pass_with_notes > pass (any fail wins; nothing exercised is never a pass)."""
    severities = {f.severity for f in findings}
    for severity, verdict in (("fail", "fail"), ("inconclusive", "inconclusive"), ("warn", "pass_with_notes")):
        if severity in severities:
            return verdict
    return "pass"


class LiveVerifier:
    """One verification run. ``run()`` never raises for engine or feed failures: they become findings."""

    def __init__(self, config: VerifyConfig, *, feed_factory: Callable[[Path, tuple], Awaitable[FeedSet]] | None = None,
                 after_pass: Callable[["LiveVerifier", int], None] | None = None, clock=_now):
        self.config = config
        self.feed_factory = feed_factory
        self.after_pass = after_pass
        self.clock = clock
        self.stop_event: asyncio.Event | None = None
        self.stop_reason: str | None = None
        self.findings: list[Finding] = []
        self.db_path: Path | None = None
        self.run_id: str | None = None
        self.engine: automation_engine.EntryEngine | None = None
        self.audit: LiveAudit | None = None
        self.guards: Guards | None = None
        self.feeds: FeedSet | None = None
        self.passes = 0
        self.pass_errors = Bounded(50)
        self.entry_events = Bounded()
        self.exit_events = Bounded()
        self.latency_candle = deque(maxlen=MAX_SAMPLES)
        self.latency_claim = deque(maxlen=MAX_SAMPLES)
        self.latency_exit = deque(maxlen=MAX_SAMPLES)
        self.latency_pass = deque(maxlen=MAX_SAMPLES)
        self.gate = {s: Counter() for s in config.symbols}
        self.gate_age = {s: deque(maxlen=MAX_SAMPLES) for s in config.symbols}
        self.rest = {s: {"samples": 0, "disagreements": 0, "mid_diff_bp": deque(maxlen=MAX_SAMPLES),
                         "last_diff": deque(maxlen=MAX_SAMPLES), "quote_time_diff_ms": deque(maxlen=MAX_SAMPLES),
                         "errors": 0} for s in config.symbols}
        self.engine_while_stale = Counter()
        self.flatten: dict = {}
        self.window_start: datetime | None = None
        self.window_end: datetime | None = None
        self.started_at = clock()
        self.expect_closed = False
        self.market_open_at_start = None
        self.report: dict | None = None
        self.report_paths: tuple[Path, Path] | None = None
        self._secrets: list[str] = []
        self.secrets = SecretCache()
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self.signals = 0                           # SIGINT/SIGTERM received
        self.finalizing = False
        self.aborted = False                       # a second signal cancelled the finalization
        self._finalize_task: asyncio.Task | None = None
        self.window_full_minute = False            # the window held at least one full completed minute
        self.app_running: str | None = None         # app backend allowed with --allow-app-running

    # -- control
    def _call(self, function):
        loop = self._event_loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            function()
        else:
            loop.call_soon_threadsafe(function)

    def request_stop(self, reason: str = "signal"):
        """Stop the window early (signal handler or test). Safe from the event loop and from worker threads. A second
        signal while shutting down cancels the remaining finalization (hung flatten or history wait)."""
        if self.stop_reason is None:
            self.stop_reason = reason
        if reason.startswith("signal"):
            self.signals += 1
        if self.signals >= 2 and not self.aborted:
            self.aborted = True
            if self._finalize_task is not None:
                self._call(self._finalize_task.cancel)
        if self.stop_event is not None:
            self._call(self.stop_event.set)        # before run() starts, run() sets the event itself

    def note(self, severity: str, code: str, message: str):
        finding = Finding(severity, code, self.secrets.redact(message))
        if finding not in self.findings:
            self.findings.append(finding)

    async def _sleep(self, seconds: float) -> bool:
        """Sleep unless stopped; True when a stop was requested."""
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=max(0.0, seconds))
            return True
        except TimeoutError:
            return False

    # -- setup
    def _setup_db(self, directory: Path) -> Path:
        db_path = (directory / "live-verify.sqlite3").resolve()
        if db_path == DEFAULT_DB_PATH.resolve() or REAL_DATA_DIR in db_path.parents:
            raise EnvironmentProblem("Refusing to use a database inside backend/data.")
        initialize_database(db_path)
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("UPDATE paper_accounts SET cash=? WHERE id=?", (str(STARTING_CASH), BOOK))
        return db_path

    def _start_run(self):
        profile = exits.default_profile(self.config.horizon)
        settings = paper_automation.AutomationStart(
            symbol=self.config.symbols[0], symbols=list(self.config.symbols), book=BOOK, strategy=self.config.strategy,
            interval=self.config.interval, short=self.config.short, long=self.config.long,
            horizon=self.config.horizon, legacy_mode=self.config.horizon in ("scalp", "intraday"),
            exit_profile=profile.to_dict(), gate_acknowledged=True, news_mode="off",
            supervisor=False, risk_overrides=self.config.risk_overrides())
        state = paper_automation.start_automation(self.db_path, settings)
        self.run_id = state["run"]["id"]
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            cash = connection.execute("SELECT cash FROM paper_accounts WHERE id=?", (BOOK,)).fetchone()
            if cash is None or Decimal(cash[0]) != STARTING_CASH:
                connection.execute("UPDATE paper_accounts SET cash=? WHERE id=?", (str(STARTING_CASH), BOOK))
        self.profile = profile.to_dict()

        def decide(*_args, **_kwargs):
            self.guards._record(self.guards.forbidden_calls, "EntryEngine.decide (model)")
            raise PermissionError("model call in the Tier 1 entry path")

        self.engine = automation_engine.EntryEngine(self.db_path, "Live verify", decide=decide)

    # -- one pass (worker thread)
    def _latest(self, connection, symbol):
        row = connection.execute(
            """SELECT source_message_json FROM observations WHERE ticker=? AND source=?
               ORDER BY source_time_ms DESC, id DESC LIMIT 1""", (symbol, SOURCE)).fetchone()
        return json.loads(row[0]) if row else None

    def _pass(self, label: str):
        started = time.perf_counter()
        paper.process_live_account(self.db_path)
        t0 = time.perf_counter()
        events, awaiting = self.engine.claim_pass()
        claimed_at = self.clock()
        self.latency_claim.append((time.perf_counter() - t0) * 1000)
        if awaiting:
            self.guards._record(self.guards.forbidden_calls, f"{len(awaiting)} job(s) awaiting a model review")
        minutes = INTERVAL_MINUTES[self.config.interval]
        for run_id, symbol, candle, status in events:
            start = datetime.strptime(candle, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            end = start + timedelta(minutes=minutes)
            if status != "already_handled":
                latency = (claimed_at - end).total_seconds() * 1000
                self.latency_candle.append(latency)
                self.entry_events.add({"t": _iso(claimed_at), "symbol": symbol, "candle": candle, "status": status,
                                       "candle_end_to_decision_ms": round(latency, 1)})
        now = self.clock()
        t0 = time.perf_counter()
        exit_events = paper_automation.monitor_exits(self.db_path, now=now)
        self.latency_exit.append((time.perf_counter() - t0) * 1000)
        for event in exit_events:
            self.exit_events.add({"t": _iso(now), "position": str(event[0])[:8], "event": [str(e) for e in event[1:]]})
        # Quote-age gates on the latest stored quote per symbol (Tier 1 functions, no network).
        check_now = self.clock()
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            active = {r[0] for r in reader.execute(
                "SELECT DISTINCT code FROM automation_positions WHERE status IN ('open','exiting')")}
            for symbol in self.config.symbols:
                counter = self.gate[symbol]
                counter["evaluations"] += 1
                message = self._latest(reader, symbol)
                if message is None:
                    counter["missing"] += 1
                    if symbol in active:
                        self.engine_while_stale["open_position_without_quote"] += 1
                    continue
                rejects, metrics = risk.check_quote_age(message, check_now, risk.STOCK_LIMITS)
                codes = {r.code for r in rejects}
                if metrics.get("quote_age_ms") is not None:
                    self.gate_age[symbol].append(metrics["quote_age_ms"])
                if codes & STALE_CODES:
                    counter["stale_rejections"] += 1
                    for code in codes & STALE_CODES:
                        counter[f"reject_{code}"] += 1
                trade_age = _ms(check_now) - int(message["time"])
                if abs(trade_age) > paper_automation.EXIT_QUOTE_MAX_AGE_MS:
                    counter["exit_price_gate_rejections"] += 1
                    if symbol in active:
                        self.engine_while_stale["open_position_on_stale_print"] += 1
        self.audit.order_attempts = self.guards.order_attempts
        self.audit.forbidden_calls = self.guards.forbidden_calls + self.guards.real_db_attempts
        self.audit.check(PassContext(self.clock(), label, exit_events, events, None, False))
        self.latency_pass.append((time.perf_counter() - started) * 1000)

    async def _rest_compare(self):
        if self.feeds is None or self.feeds.rest is None:
            return
        try:
            quotes = await asyncio.wait_for(self.feeds.rest(self.config.symbols), timeout=10)
        except Exception as error:
            for symbol in self.config.symbols:
                self.rest[symbol]["errors"] += 1
            log.warning("REST comparison failed (%s).", type(error).__name__)
            return

        def latest():
            with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
                return {s: self._latest(reader, s) for s in self.config.symbols}

        stream = await asyncio.to_thread(latest)
        for symbol in self.config.symbols:
            rest, live = quotes.get(symbol), stream.get(symbol)
            if not rest or not live:
                continue
            item = self.rest[symbol]
            item["samples"] += 1
            if rest.get("last") is not None and live.get("last") is not None:
                item["last_diff"].append(abs(float(rest["last"]) - float(live["last"])))
            if rest.get("quote_time_ms") and live.get("quote_time_ms"):
                item["quote_time_diff_ms"].append(abs(int(rest["quote_time_ms"]) - int(live["quote_time_ms"])))
            if None not in (rest.get("bid"), rest.get("ask"), live.get("bid"), live.get("ask")):
                rest_mid = (float(rest["bid"]) + float(rest["ask"])) / 2
                live_mid = (float(live["bid"]) + float(live["ask"])) / 2
                if rest_mid > 0:
                    diff = abs(rest_mid - live_mid) / rest_mid * 10_000
                    item["mid_diff_bp"].append(diff)
                    synced = rest.get("quote_time_ms") and live.get("quote_time_ms") and \
                        abs(int(rest["quote_time_ms"]) - int(live["quote_time_ms"])) <= REST_SYNC_MS
                    if diff > REST_DISAGREE_BP and synced:
                        item["disagreements"] += 1

    # -- shutdown
    def _flatten_open(self) -> dict:
        """Stop the run (no new entries; pending entry orders rejected) and route one time-cutoff SELL per open
        position through the exit engine's own router."""
        paper_automation.stop_automation(self.db_path, self.run_id)
        routed = []
        now = self.clock()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.row_factory = sqlite3.Row
            rows = _rows(connection, "SELECT * FROM automation_positions WHERE status='open'")
        for row in rows:
            decision = risk.ExitDecision("exit", "time_cutoff")
            result = paper_automation._route_exit(self.db_path, row, decision, {}, None, now)
            routed.append({"position": row["id"][:8], "symbol": row["code"], "quantity": row["quantity"],
                           "result": result})
        return {"routed": routed}

    def _active_positions(self) -> list[dict]:
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            return _rows(reader, "SELECT id, code, status, quantity FROM automation_positions "
                                 "WHERE status IN ('pending','open','exiting','error')")

    async def _shutdown_flatten(self, budget: float):
        try:
            self.flatten = await asyncio.to_thread(self._flatten_open)
        except Exception as error:
            self.note("fail", "unhandled_exception", f"flatten failed: {type(error).__name__}: {error}")
            return
        deadline = time.monotonic() + max(0.0, budget)
        while time.monotonic() < deadline:
            active = await asyncio.to_thread(self._active_positions)
            if not active:
                break
            try:
                await asyncio.to_thread(self._pass, "shutdown")
            except Exception as error:
                self.pass_errors.add(self.secrets.redact(f"shutdown: {type(error).__name__}: {error}"))
            await asyncio.sleep(min(1.0, self.config.pass_seconds))
        self.audit.final = True
        try:
            await asyncio.to_thread(self._pass, "final")
        except Exception as error:
            self.pass_errors.add(self.secrets.redact(f"final: {type(error).__name__}: {error}"))
        active = await asyncio.to_thread(self._active_positions)
        self.flatten["still_active"] = [{"position": p["id"][:8], "symbol": p["code"], "status": p["status"],
                                         "quantity": p["quantity"]} for p in active]
        if self.flatten["routed"] and not active:
            self.note("info", "flattened_on_shutdown",
                      f"{len(self.flatten['routed'])} open paper position(s) flattened in the temporary ledger.")
        if active:
            self.note("warn", "flatten_incomplete",
                      f"{len(active)} paper position(s) in the temporary ledger were still active at shutdown (no "
                      "print in regular hours to fill the flatten order); the ledger is discarded.")

    # -- main
    async def run(self) -> dict:
        self.stop_event = asyncio.Event()
        self._event_loop = asyncio.get_running_loop()
        if self.stop_reason is not None:
            self.stop_event.set()
        self._secrets = secret_values()
        hard_limit = None
        root = Path(self.config.tmp_root or Path(".bullward-local") / "live" / "tmp")
        root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="run-", dir=root))
        try:
            self.db_path = self._setup_db(directory)
            self.guards = Guards(self.db_path)
            # An empty value is an explicit override in settings.setting: no model key, no test mode, no overnight.
            env = {"INVEST_OBSERVATIONS_DB": str(self.db_path), "INVEST_PAPER_TEST_MODE": "",
                   "INVEST_ALLOW_OVERNIGHT": "", "OPENAI_API_KEY": "", "SCHWAB_LIVE_ORDERS": ""}
            with self.guards.stack(env):
                start, self.market_open_at_start = plan_start(self.config, self.clock())
                wait = (start - self.clock()).total_seconds()
                if wait > 0:
                    log.warning("Waiting %.0f s for the market open (start %s ET).", wait,
                                start.astimezone(ET).strftime("%H:%M"))
                    if await self._sleep(wait):
                        self.note("fail", "not_run", "Stopped before the measurement window started.")
                        return self._finish()
                self.expect_closed = not market_open(self.clock())
                self.audit = LiveAudit(self.db_path, STARTING_CASH, expect_closed=self.expect_closed,
                                       order_attempts=self.guards.order_attempts)
                await asyncio.to_thread(self._start_run)
                self.window_start = self.clock()
                limit = self.config.minutes * 60
                hard_limit = asyncio.get_running_loop().time() + limit + self.config.grace_seconds
                try:
                    self.feeds = await asyncio.wait_for(self._make_feeds(), timeout=60)
                    await self.feeds.start()
                    await self._loop(limit)
                except Exception as error:
                    self.note("fail", "unhandled_exception", f"{type(error).__name__}: {error}")
                    log.exception("Live verification loop failed")
                self.window_end = self.clock()
                remaining = lambda: max(1.0, hard_limit - asyncio.get_running_loop().time())
                await self._finalize_guarded(remaining)
                return self._finish()
        except EnvironmentProblem:
            raise
        except Exception as error:
            self.note("fail", "unhandled_exception", f"{type(error).__name__}: {error}")
            log.exception("Live verification failed")
            return self._finish()
        finally:
            if not self.config.keep_db:
                import shutil
                shutil.rmtree(directory, ignore_errors=True)

    async def _finalize_guarded(self, remaining):
        """Finalization (flatten, feed stop, candle fidelity) bounded by the hard limit and cancellable by a second
        signal; feed clients are always closed afterwards."""
        self.finalizing = True
        task = asyncio.ensure_future(self._finalize(remaining))
        self._finalize_task = task
        if self.aborted:
            task.cancel()
        try:
            await asyncio.wait_for(task, timeout=remaining())
        except TimeoutError:
            self.note("fail", "hard_time_limit", "Finalization exceeded the hard limit (--minutes plus "
                      f"{self.config.grace_seconds:g} s); the report is partial.")
        except asyncio.CancelledError:
            if not self.aborted:
                raise
        finally:
            if self.aborted:
                self.note("inconclusive", "aborted", "A second signal during shutdown cancelled the remaining "
                          "finalization (flatten wait, history fetch); the report holds what was measured.")
            budget = 2.0 if self.aborted else 10.0
            if self.feeds is not None:
                with suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(self.feeds.stop(), timeout=budget)
                with suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(self.feeds.close(), timeout=budget)

    async def _make_feeds(self) -> FeedSet:
        if self.feed_factory is not None:
            return await self.feed_factory(self.db_path, self.config.symbols)
        if self.config.fixture is not None:
            fixture = json.loads(Path(self.config.fixture).read_text(encoding="utf-8"))
            return fixture_feedset(self.db_path, self.config.symbols, fixture)
        return await schwab_feedset(self.db_path, self.config.symbols)

    async def _loop(self, limit: float):
        loop = asyncio.get_running_loop()
        end = loop.time() + limit
        next_rest = loop.time() + min(5.0, self.config.rest_compare_seconds)
        while loop.time() < end and not self.stop_event.is_set():
            self.passes += 1
            try:
                await asyncio.to_thread(self._pass, f"pass:{self.passes}")
            except Exception as error:
                self.pass_errors.add(self.secrets.redact(f"pass {self.passes}: {type(error).__name__}: {error}"))
                log.exception("Verification pass failed")
            self.feeds.sample()
            if self.after_pass is not None:
                await asyncio.to_thread(self.after_pass, self, self.passes)
            if loop.time() >= next_rest:
                await self._rest_compare()
                next_rest = loop.time() + self.config.rest_compare_seconds
            if await self._sleep(min(self.config.pass_seconds, max(0.0, end - loop.time()))):
                break
        if self.stop_reason is None:
            self.stop_reason = "deadline"

    async def _finalize(self, remaining):
        if self.run_id is not None:
            await self._shutdown_flatten(min(self.config.flatten_wait_seconds, remaining() / 3))
        if self.feeds is not None:
            await self.feeds.stop()
            await self._candles(remaining)

    async def _candles(self, remaining):
        """Candle fidelity: live-built minutes inside the window against broker minute history."""
        self.candles = {}
        if self.window_start is None or self.window_end is None:
            return
        first = (self.window_start + timedelta(minutes=1)).replace(second=0, microsecond=0)
        last = self.window_end.replace(second=0, microsecond=0)
        self.window_full_minute = last > first
        if self.feeds is None or self.feeds.history is None or last <= first:
            for symbol in self.config.symbols:
                self.candles[symbol] = {"skipped": "window shorter than one full minute" if last <= first else
                                        "no history source"}
            return
        for symbol in self.config.symbols:
            # Compare from the first full minute after the symbol's first stored quote (the feed connects a few
            # seconds into the window, so its first minute is partial).
            first_obs = await asyncio.to_thread(self._first_received_ms, symbol)
            floor = max(_ms(first), (first_obs // 60_000 + 1) * 60_000) if first_obs is not None else _ms(first)
            live = await asyncio.to_thread(live_minutes, self.db_path, symbol, first, last)
            live = [c for c in live if _ms(datetime.fromisoformat(c["timestamp"].replace("Z", "+00:00"))) >= floor]
            try:
                history = await asyncio.wait_for(self.feeds.history(symbol, _ms(first), _ms(last)),
                                                 timeout=min(20.0, remaining()))
                history = [bar for bar in history if floor <= bar["datetime"] < _ms(last)]
            except asyncio.CancelledError:
                self.candles[symbol] = {"error": "history fetch cancelled", "live_bars": len(live)}
                raise
            except Exception as error:
                self.candles[symbol] = {"error": f"history unavailable ({type(error).__name__})",
                                        "live_bars": len(live)}
                continue
            self.candles[symbol] = compare_candles(
                live, history, tol_bp=self.config.price_tol_bp, tol_abs=self.config.price_tol_abs,
                volume_tol_pct=self.config.volume_tol_pct, max_mismatch_frac=self.config.max_mismatch_frac,
                max_missing_frac=self.config.max_missing_frac, gross_mult=self.config.gross_tol_mult)

    def _first_received_ms(self, symbol):
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            row = reader.execute("SELECT min(received_at_utc) FROM observations WHERE ticker=? AND source=?",
                                 (symbol, SOURCE)).fetchone()
        return _ms(datetime.fromisoformat(row[0])) if row and row[0] else None

    # -- report
    def _engine_report(self) -> dict:
        if self.db_path is None or not self.db_path.exists() or self.run_id is None:
            return {}
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            jobs = _rows(reader, """SELECT j.id, j.symbol, j.candle, j.cutoff, j.status, j.reason, j.order_id,
                                           s.snapshot_json FROM paper_automation_jobs j
                                    LEFT JOIN decision_snapshots s ON s.id=j.snapshot_id
                                    WHERE j.run_id=? ORDER BY j.candle, j.symbol""", (self.run_id,))
            orders = _rows(reader, """SELECT o.id, o.symbol, o.side, o.quantity, o.status, o.reason, o.request_id,
                                             o.submitted_at, f.price AS fill_price, f.executed_at
                                      FROM paper_orders o LEFT JOIN paper_fills f ON f.order_id=o.id
                                      WHERE o.account_id=? ORDER BY o.id""", (BOOK,))
            positions = _rows(reader, "SELECT * FROM automation_positions ORDER BY created_at")
            account = dict(reader.execute("SELECT cash, realized FROM paper_accounts WHERE id=?", (BOOK,)).fetchone()
                           or {})
            equity = paper_automation.portfolio_equity(reader, BOOK)
        decisions_ = []
        for job in jobs[-MAX_EVENTS:]:
            snapshot = json.loads(job.pop("snapshot_json") or "null") or {}
            facts = snapshot.get("facts") or {}
            signal_ = facts.get("signal") or {}
            sizing = facts.get("sizing") or {}
            decisions_.append({
                "symbol": job["symbol"], "candle": job["candle"], "status": job["status"], "reason": job["reason"],
                "order_id": job["order_id"], "close": facts.get("close"),
                "signal": {k: signal_.get(k) for k in ("crossover", "ready", "explanation") if k in signal_},
                "missing": snapshot.get("missing"),
                "sizing": {k: sizing.get(k) for k in ("quantity", "risk_quantity", "equity", "risk_pct",
                                                      "stop_distance", "slippage", "multiplier", "limited_by",
                                                      "reason") if k in sizing},
            })
        status_counts = Counter(j["status"] for j in jobs)
        reasons = Counter(j["reason"] for j in jobs if j["status"] in ("skipped", "no_order") and j["reason"])
        pos_report = []
        for p in positions:
            sizing = json.loads(p["sizing"] or "{}")
            pos_report.append({
                "id": p["id"][:8], "symbol": p["code"], "status": p["status"], "quantity": p["quantity"],
                "entry_price": p["entry_price"], "opened_at": p["opened_at"], "closed_at": p["closed_at"],
                "exit_reason": p["exit_reason"], "exit_price": p["exit_price"], "note": p["note"],
                "sizing": {k: sizing.get(k) for k in ("quantity", "risk_quantity", "equity", "risk_pct",
                                                      "stop_distance", "slippage", "dollars_at_risk", "limited_by")
                           if k in sizing}})
        cash = Decimal(account.get("cash") or STARTING_CASH)
        total = Decimal(equity["equity"]) if equity else cash
        return {
            "run_id": self.run_id[:8], "claims": len(jobs), "decision_status": dict(status_counts),
            "skip_reasons": dict(reasons.most_common(20)), "entry_decisions": decisions_,
            "orders": orders[-MAX_EVENTS:], "orders_created": len(orders),
            "buy_orders": sum(1 for o in orders if o["side"] == "buy"),
            "sell_orders": sum(1 for o in orders if o["side"] == "sell"),
            "positions": pos_report,
            "positions_opened": sum(1 for p in positions if p["opened_at"]),
            "positions_closed": sum(1 for p in positions if p["status"] == "closed"),
            "entry_checks": (self.audit.entries if self.audit else [])[-MAX_EVENTS:],
            "exit_events": self.exit_events.to_list(), "exit_events_dropped": self.exit_events.dropped,
            "entry_events": self.entry_events.to_list(), "entry_events_dropped": self.entry_events.dropped,
            "final": {"starting_cash": str(STARTING_CASH), "cash": str(cash), "realized": account.get("realized"),
                      "equity": str(total), "pnl": str(total - STARTING_CASH),
                      "equity_source": equity.get("source") if equity else None},
        }

    def _assess(self, metrics: dict):
        """Findings from the metrics. Fail: invariant violations, order attempts, unhandled exceptions, candles
        outside tolerance, and open-market runs that did not exercise the plumbing (silent symbol, stream never
        connected or still failing, no candle compared over a full minute, history error, no claims). Inconclusive:
        closed-market rehearsals whose feed never connected or received no quote. Warn: anything an operator should
        read before trusting the run."""
        safety = metrics["safety"]
        if safety["real_order_attempts"]:
            self.note("fail", "real_order_attempt", f"{len(safety['real_order_attempts'])} order/account call(s) were "
                      f"attempted and blocked: {safety['real_order_attempts'][:3]}")
        if safety["forbidden_calls"]:
            self.note("fail", "forbidden_call", f"Model, news or option-network calls in the Tier 1 path: "
                      f"{safety['forbidden_calls'][:3]}")
        if safety["real_db_attempts"]:
            self.note("fail", "real_database_access", "Something tried to open the real backend/data database.")
        for failure in metrics["invariants"]["failures"]:
            self.note("fail", f"invariant:{failure['name']}", f"{failure['detail']} (at {failure['step']})")
        if self.pass_errors.total:
            self.note("fail", "unhandled_exception", f"{self.pass_errors.total} verification pass(es) raised: "
                      f"{self.pass_errors.to_list()[:3]}")
        engine = metrics.get("engine") or {}
        if self.audit is not None and self.audit.stale_rejected:
            self.note("info", "stale_entries_expired", f"{len(self.audit.stale_rejected)} buy order(s) were submitted on "
                      "a print older than 60 s and rejected by the venue as expired (no entry).")
        slow = [e["order"] for e in engine.get("entry_checks", []) if e.get("older_than_stock_gate")]
        if slow:
            self.note("warn", "entry_quote_older_than_stock_gate",
                      f"{len(slow)} buy order(s) were submitted when the latest print was older than the "
                      f"{risk.STOCK_LIMITS.max_quote_age_ms / 1000:g} s stock quote-age gate. The entry gate is checked "
                      "at the claim, so a large gap means the gate or the print timing needs a look.")
        if getattr(self, "app_running", None):
            self.note("warn", "app_running", f"An app backend was running at {self.app_running} "
                      "(--allow-app-running): its Schwab stream login competes with this run's.")
        quotes = metrics["quotes"]
        stream = metrics.get("stream") or {}
        total_quotes = sum(item["stored"]["count"] for item in quotes.values())
        wanted = bool(stream.get("stream_wanted"))
        never_connected = wanted and (not stream.get("stream") or not stream.get("connects"))
        still_failing = bool(stream.get("connect_failures_since_success")) and bool(stream.get("connects"))
        ran = self.window_start is not None and self.feeds is not None
        if self.expect_closed:
            stale = sum(m["gate"].get("stale_rejections", 0) + m["gate"].get("missing", 0) for m in quotes.values())
            if engine.get("buy_orders"):
                self.note("fail", "entry_while_closed", f"{engine['buy_orders']} entry order(s) with the market closed.")
            if ran and never_connected:
                self.note("inconclusive", "feed_never_connected", "Closed-market rehearsal: the stream never connected "
                          f"({stream.get('connect_failures', 0)} failed attempt(s)); nothing was exercised.")
            if ran and not total_quotes:
                self.note("inconclusive", "no_quotes_at_all", "Closed-market rehearsal: no quote arrived for any "
                          "symbol; nothing was exercised.")
            if total_quotes and stale:
                self.note("info", "closed_market_rehearsal",
                          f"Market closed: 0 entries, {stale} stale or missing quote rejection(s) by the age gates "
                          "(expected).")
            elif total_quotes:
                self.note("warn", "age_gate_not_exercised", "Market closed but no quote was rejected as stale or "
                          "missing; check the quote stamps.")
        elif ran:
            if wanted and not stream.get("stream"):
                self.note("fail", "no_stream", "The Schwab stream was wanted but no stream adapter could be created; "
                          "feeds polled REST.")
            elif never_connected:
                self.note("fail", "stream_never_connected", f"The stream never connected "
                          f"({stream.get('connect_failures', 0)} failed attempt(s)).")
            elif still_failing:
                self.note("fail", "stream_down_at_end", f"The stream was still failing to reconnect at the end "
                          f"({stream['connect_failures_since_success']} failed attempt(s) since the last connect).")
            elif stream.get("connect_failures"):
                self.note("warn", "stream_connect_failures", f"{stream['connect_failures']} stream connect attempt(s) "
                          "failed before a later connect succeeded.")
        elif not self.aborted and not self.findings:
            self.note("inconclusive", "not_exercised", "The measurement window never started.")
        for symbol, item in quotes.items():
            if not item["stored"]["count"]:
                if not self.expect_closed and ran:
                    self.note("fail", "no_quotes", f"{symbol}: no quotes were recorded in an open-market window.")
                elif ran and total_quotes:
                    self.note("warn", "no_quotes", f"{symbol}: no quotes were recorded in the window.")
                continue
            providers = item["stored"]["providers"]
            expected = self.feeds.venue if self.feeds else None
            others = {k: v for k, v in providers.items() if k != expected}
            if expected and others:
                self.note("warn", "provider_fallback", f"{symbol}: {sum(others.values())} quote(s) came from "
                          f"{sorted(others)} instead of {expected}.")
            if item["stored"]["delayed"]:
                self.note("warn", "delayed_quotes", f"{symbol}: {item['stored']['delayed']} delayed quote(s) stored.")
            if item["stored"]["gaps_over_30s"] and not self.expect_closed:
                self.note("warn", "update_gaps", f"{symbol}: {item['stored']['gaps_over_30s']} gap(s) over "
                          f"{GAP_WARN_SECONDS:g} s between quotes (max {item['stored']['update_gap_s'].get('max')} s).")
            p95 = item["stored"]["recv_minus_quote_time_ms"].get("p95")
            if p95 is not None and p95 > risk.STOCK_LIMITS.max_feed_latency_ms and not self.expect_closed:
                self.note("warn", "feed_latency", f"{symbol}: p95 receipt minus quote time is {p95} ms (gate "
                          f"{risk.STOCK_LIMITS.max_feed_latency_ms} ms).")
            if not self.expect_closed and item["gate"].get("stale_rejections"):
                self.note("warn", "stale_quotes_open_market",
                          f"{symbol}: {item['gate']['stale_rejections']} of {item['gate'].get('evaluations', 0)} "
                          "gate evaluations rejected the latest quote as stale during the session.")
            if item["rest"]["disagreements"]:
                self.note("warn", "stream_rest_disagreement", f"{symbol}: {item['rest']['disagreements']} REST sample(s) "
                          f"disagreed with the stream by more than {REST_DISAGREE_BP:g} bp at synced quote times.")
        rest_errors = sum(item["rest"]["errors"] for item in quotes.values())
        if rest_errors:
            self.note("warn", "rest_errors", f"{rest_errors} REST comparison request(s) failed"
                      f"{'; no REST sample succeeded' if not any(i['rest']['samples'] for i in quotes.values()) else ''}.")
        if stream.get("reconnects") and not self.expect_closed:
            self.note("warn", "stream_reconnects", f"The stream reconnected {stream['reconnects']} time(s).")
        if self.feeds is not None and self.feeds.adapter is None and not stream.get("stream_wanted"):
            self.note("warn", "no_stream", "No stream adapter; feeds polled REST.")
        finished = not self.aborted
        candles = metrics.get("candles") or {}
        for symbol in self.config.symbols if ran and finished else ():
            result = candles.get(symbol)
            if result is None or "within_tolerance" not in result:
                detail = (result or {}).get("error") or (result or {}).get("skipped") or "not compared"
                if result and "error" in result:
                    self.note("warn" if self.expect_closed else "fail", "history_error",
                              f"{symbol}: broker minute history could not be fetched ({detail}).")
                elif self.window_full_minute and not self.expect_closed:
                    self.note("fail", "candles_not_compared", f"{symbol}: no candle comparison over a window with a "
                              f"full completed minute ({detail}).")
                continue
            if not result["compared"]:
                if self.window_full_minute and not self.expect_closed:
                    self.note("fail", "candles_not_compared", f"{symbol}: no candle could be compared over a window "
                              f"with a full completed minute ({result['live_bars']} live bars, "
                              f"{result['history_bars']} history bars).")
                elif self.expect_closed:
                    self.note("info", "candles_not_compared", f"{symbol}: no candle compared (market closed).")
                continue
            if not result["within_tolerance"]:
                self.note("fail", "candle_mismatch", f"{symbol}: live candles disagree with broker history: "
                          f"{'; '.join(result['problems'])}.")
            elif result["mismatch_count"] or result["missing_count"]:
                self.note("warn", "candle_differences", f"{symbol}: {result['mismatch_count']} bar(s) outside "
                          f"tolerance and {result['missing_count']} missing of {result['history_bars']} (within limits).")
        if ran and finished and not self.expect_closed and not engine.get("claims") and self.window_end and \
                (self.window_end - self.window_start).total_seconds() >= 180:
            self.note("fail", "no_claims", "The entry engine claimed no candles during an open-market window of three "
                      "minutes or more.")
        if self.stop_reason and self.stop_reason.startswith("signal"):
            self.note("warn", "interrupted", f"Stopped early by {self.stop_reason}; the window was shortened.")

    def _finish(self) -> dict:
        metrics = {"quotes": {}, "stream": None, "candles": getattr(self, "candles", {}), "engine": {},
                   "latency_ms": {}, "invariants": {"passes": {}, "failures": []}, "failure_handling": {},
                   "safety": {}}
        try:
            if self.db_path is not None and self.db_path.exists() and self.window_start is not None:
                end = self.window_end or self.clock()
                for symbol in self.config.symbols:
                    rest = self.rest[symbol]
                    metrics["quotes"][symbol] = {
                        "stored": quote_metrics(self.db_path, symbol, self.window_start - timedelta(seconds=5),
                                                end + timedelta(minutes=5)),
                        "gate": dict(self.gate[symbol]),
                        "gate_quote_age_ms": percentiles(self.gate_age[symbol], (50, 95)),
                        "rest": {"samples": rest["samples"], "disagreements": rest["disagreements"],
                                 "errors": rest["errors"], "mid_diff_bp": percentiles(rest["mid_diff_bp"], (50, 95)),
                                 "last_diff": percentiles(rest["last_diff"], (50, 95)),
                                 "quote_time_diff_ms": percentiles(rest["quote_time_diff_ms"], (50, 95))},
                    }
                metrics["engine"] = self._engine_report()
        except Exception as error:
            self.note("fail", "unhandled_exception", f"report metrics failed: {type(error).__name__}: {error}")
        metrics["stream"] = self.feeds.status() if self.feeds is not None else None
        metrics["latency_ms"] = {"candle_end_to_decision": percentiles(self.latency_candle),
                                 "claim_pass": percentiles(self.latency_claim),
                                 "exit_pass": percentiles(self.latency_exit),
                                 "full_pass": percentiles(self.latency_pass)}
        if self.audit is not None:
            metrics["invariants"] = {
                "passes": dict(self.audit.passes),
                "failures": [asdict(f) for f in self.audit.failures][:100],
                "transient_stop_breaches": self.audit.transient_breaches,
                "stats": {k: str(v) for k, v in self.audit.stats.items()},
            }
        metrics["failure_handling"] = {
            "passes": self.passes, "pass_errors": self.pass_errors.to_list(),
            "engine_while_quotes_stale_or_missing": dict(self.engine_while_stale),
            "gate_by_symbol": {s: dict(c) for s, c in self.gate.items()},
            "skip_reasons": (metrics["engine"] or {}).get("skip_reasons", {}),
            "flatten_on_shutdown": self.flatten,
        }
        metrics["safety"] = {
            "real_order_attempts": list(self.guards.order_attempts) if self.guards else [],
            "forbidden_calls": list(self.guards.forbidden_calls) if self.guards else [],
            "real_db_attempts": list(self.guards.real_db_attempts) if self.guards else [],
            "database": "temporary (deleted after the run)" if not self.config.keep_db else str(self.db_path),
            "venue": "local paper simulation", "live_orders_flag": "refused when set",
        }
        try:
            self._assess(metrics)
        except Exception as error:
            self.note("fail", "unhandled_exception", f"assessment failed: {type(error).__name__}: {error}")
        verdict = verdict_for(self.findings)
        order = {name: i for i, name in enumerate(SEVERITIES)}
        report = {
            "tool": "live_verify", "version": VERSION, "verdict": verdict,
            "exit_code": VERDICT_EXIT[verdict],
            "findings": [asdict(f) for f in sorted(self.findings, key=lambda f: order[f.severity])],
            "window": {"started_at": _iso(self.window_start), "ended_at": _iso(self.window_end),
                       "planned_minutes": self.config.minutes,
                       "actual_seconds": round((self.window_end - self.window_start).total_seconds(), 1)
                       if self.window_start and self.window_end else None,
                       "stopped_by": self.stop_reason, "market_open_at_start": self.market_open_at_start,
                       "closed_market_mode": self.expect_closed},
            "config": {**self.config.to_dict(), "starting_cash": str(STARTING_CASH), "book": "local paper (temporary)",
                       "risk_overrides": self.config.risk_overrides(),
                       "exit_profile": getattr(self, "profile", None), "engine_versions": engine_versions()},
            "metrics": metrics,
        }
        self.report = report
        return report


# --- Output -------------------------------------------------------------------------------------------------

def _fmt(value) -> str:
    return "-" if value is None else str(value)


def _stream_line(stream: dict | None) -> str:
    if not stream:
        return "- Stream: not started."
    modes = ", ".join(f"{k} {v} s" for k, v in stream.get("mode_seconds", {}).items()) or "-"
    return (f"- Stream: venue {_fmt(stream.get('venue'))}, adapter {'on' if stream.get('stream') else 'off'}, "
            f"modes {modes}, reconnects {stream.get('reconnects', 0)}, connect failures "
            f"{stream.get('connect_failures', 0)}, fallback reasons {stream.get('fallback_reasons') or '-'}.")


def markdown_summary(report: dict) -> str:
    cfg, window, metrics = report["config"], report["window"], report["metrics"]
    lines = [
        f"### Live paper verification ({report['version']}): **{report['verdict']}**",
        "",
        "Verdicts: `pass` and `pass_with_notes` (exit 0), `fail` (exit 1), `inconclusive` (exit 2: nothing was "
        "exercised, or a second signal aborted the shutdown).",
        "",
        f"- Window: {_fmt(window['started_at'])} to {_fmt(window['ended_at'])} "
        f"({_fmt(window['actual_seconds'])} s of {cfg['minutes']} min planned; stopped by {_fmt(window['stopped_by'])}; "
        f"{'closed-market rehearsal' if window['closed_market_mode'] else 'market open'}).",
        f"- Config: {', '.join(cfg['symbols'])}, {cfg['interval']} {cfg['horizon']} profile, {cfg['strategy']} "
        f"{cfg['short']}/{cfg['long']}, risk {cfg['risk_pct']:.2%}, {cfg['mode']} data, "
        f"git {_fmt(cfg['engine_versions'].get('git_head'))}.",
        "",
        "| Severity | Code | Finding |", "| --- | --- | --- |",
    ]
    for finding in report["findings"] or [{"severity": "-", "code": "-", "message": "No findings."}]:
        message = str(finding["message"]).replace("|", "/").replace("\n", " ")
        lines.append(f"| {finding['severity']} | {finding['code']} | {message} |")
    lines += ["", "| Symbol | Quotes | Providers | recv-quote p50/p95/max ms | Stale rejections | Missing | "
                  "Gaps >30 s | REST samples / disagreements |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for symbol, item in metrics["quotes"].items():
        stored, gate, lat = item["stored"], item["gate"], item["stored"]["recv_minus_quote_time_ms"]
        lines.append(f"| {symbol} | {stored['count']} | {', '.join(f'{k}:{v}' for k, v in stored['providers'].items())} | "
                     f"{_fmt(lat.get('p50'))}/{_fmt(lat.get('p95'))}/{_fmt(lat.get('max'))} | "
                     f"{gate.get('stale_rejections', 0)}/{gate.get('evaluations', 0)} | {gate.get('missing', 0)} | "
                     f"{stored['gaps_over_30s']} | {item['rest']['samples']} / {item['rest']['disagreements']} |")
    if metrics["candles"]:
        lines += ["", "| Symbol | Live bars | History bars | Compared | Mismatches | Missing | Within tolerance |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for symbol, result in metrics["candles"].items():
            if "within_tolerance" in result:
                lines.append(f"| {symbol} | {result['live_bars']} | {result['history_bars']} | {result['compared']} | "
                             f"{result['mismatch_count']} | {result['missing_count']} | {result['within_tolerance']} |")
            else:
                lines.append(f"| {symbol} | - | - | - | - | - | not compared ({next(iter(result.values()))}) |")
    engine, latency, inv = metrics.get("engine") or {}, metrics["latency_ms"], metrics["invariants"]
    final = engine.get("final") or {}
    lines += [
        "",
        f"- Engine: {engine.get('claims', 0)} candle claims {engine.get('decision_status', {})}, "
        f"{engine.get('orders_created', 0)} orders ({engine.get('buy_orders', 0)} buy / {engine.get('sell_orders', 0)} "
        f"sell), {engine.get('positions_opened', 0)} positions opened, {engine.get('positions_closed', 0)} closed; "
        f"final equity {_fmt(final.get('equity'))} (P&L {_fmt(final.get('pnl'))}).",
        f"- Latency: candle end to decision p50/p95 {_fmt(latency['candle_end_to_decision'].get('p50'))}/"
        f"{_fmt(latency['candle_end_to_decision'].get('p95'))} ms over {latency['candle_end_to_decision']['count']} "
        f"decisions; full pass p95 {_fmt(latency['full_pass'].get('p95'))} ms.",
        f"- Invariants: {len(inv.get('failures', []))} failure(s) over {metrics['failure_handling'].get('passes', 0)} "
        f"passes; checked {', '.join(sorted(inv.get('passes', {})))}.",
        _stream_line(metrics.get("stream")),
        f"- Safety: order attempts {len(metrics['safety'].get('real_order_attempts', []))}, forbidden calls "
        f"{len(metrics['safety'].get('forbidden_calls', []))}, database {metrics['safety'].get('database')}.",
    ]
    return "\n".join(lines) + "\n"


def write_report(report: dict, out: Path, secrets: list[str] | None = None) -> tuple[Path, Path]:
    secrets = secret_values() if secrets is None else secrets
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = redact(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", secrets)
    out.write_text(text, encoding="utf-8")
    md = out.with_suffix(".md")
    md.write_text(redact(markdown_summary(report), secrets), encoding="utf-8")
    return out, md


# --- CLI ----------------------------------------------------------------------------------------------------

def _csv(value: str) -> tuple[str, ...]:
    items = tuple(item.strip().upper() for item in value.split(",") if item.strip())
    if not items:
        import argparse
        raise argparse.ArgumentTypeError("enter at least one comma-separated symbol")
    return items


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(
        prog="python -m scripts.live_verify",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Read-only live paper verification of the Tier 1 entry and exit engines (paper only).",
        epilog="One Schwab streamer login at a time: the tool opens its own Schwab stream and runs the token\n"
               "refresher. A running app backend that also streams would be kicked (or kick the tool) and both\n"
               "would race on schwab-token.json. At startup the tool probes /api/health on the --app-url list\n"
               "(default http://127.0.0.1:8001 and http://127.0.0.1:8000) and exits 2 when a backend answers:\n"
               "stop the backend, or restart it with INVEST_SCHWAB_STREAM=0, then rerun (--allow-app-running\n"
               "overrides with a warning; --no-app-check skips the probe; fixture runs skip it).\n\n"
               "Verdicts and exit codes: pass / pass_with_notes 0, fail 1, inconclusive 2 (nothing was exercised,\n"
               "e.g. a closed-market rehearsal whose feed never connected, or a run aborted by a second Ctrl-C);\n"
               "usage and environment errors also exit 2. A second SIGINT/SIGTERM during shutdown cancels the\n"
               "remaining finalization and writes the report with what exists.")
    parser.add_argument("--symbols", type=_csv, default=("SPY", "QQQ"))
    parser.add_argument("--minutes", type=float, default=45.0, help="measurement window in minutes (default 45)")
    parser.add_argument("--interval", default="1m", choices=automation_engine.SUPPORTED_INTERVALS)
    parser.add_argument("--horizon", choices=("scalp", "intraday"),
                        help="exit profile horizon (default: the interval's horizon; 1m and 5m are scalp)")
    parser.add_argument("--strategy", default="ema_cross")
    parser.add_argument("--short", type=int, default=9)
    parser.add_argument("--long", type=int, default=21)
    parser.add_argument("--risk-pct", type=float, default=0.0025, help="risk per trade as a fraction (default 0.0025)")
    parser.add_argument("--wait-for-open", action="store_true", help="sleep until 09:31 ET on a trading day")
    parser.add_argument("--allow-closed", action="store_true", help="run now with the market closed (rehearsal)")
    parser.add_argument("--fixture", type=Path, help="replay a JSON fixture instead of live Schwab data")
    parser.add_argument("--out", type=Path, default=Path(".bullward-local/live/report.json"))
    parser.add_argument("--pass-seconds", type=float, default=automation_engine.PASS_SECONDS)
    parser.add_argument("--rest-compare-seconds", type=float, default=30.0)
    parser.add_argument("--price-tol-bp", type=float, default=3.0)
    parser.add_argument("--price-tol-abs", type=float, default=0.03)
    parser.add_argument("--keep-db", action="store_true", help="keep the temporary ledger for inspection")
    parser.add_argument("--tmp-dir", type=Path, help="parent of the temporary ledger (default .bullward-local/live/tmp)")
    parser.add_argument("--app-url", action="append", dest="app_urls", metavar="URL",
                        help="app backend base URL to probe for /api/health (repeatable; default "
                             + " and ".join(APP_URLS) + ")")
    parser.add_argument("--no-app-check", action="store_true", help="skip the running-backend probe")
    parser.add_argument("--allow-app-running", action="store_true",
                        help="run even when an app backend answers (its Schwab stream may be kicked)")
    return parser


def config_from_args(args) -> VerifyConfig:
    return VerifyConfig(symbols=args.symbols, minutes=args.minutes, interval=args.interval, horizon=args.horizon,
                        strategy=args.strategy, short=args.short, long=args.long, risk_pct=args.risk_pct,
                        wait_for_open=args.wait_for_open, allow_closed=args.allow_closed, out=args.out,
                        fixture=args.fixture, pass_seconds=args.pass_seconds,
                        rest_compare_seconds=args.rest_compare_seconds, price_tol_bp=args.price_tol_bp,
                        price_tol_abs=args.price_tol_abs, keep_db=args.keep_db, tmp_root=args.tmp_dir,
                        app_urls=tuple(args.app_urls) if args.app_urls else APP_URLS, app_check=not args.no_app_check,
                        allow_app_running=args.allow_app_running)


async def run_verification(config: VerifyConfig, *, install_signals: bool = True, app_probe=None,
                           **options) -> tuple[int, dict]:
    """Preflight, run and write the report. Returns (exit code, report)."""
    preflight(config)
    plan_start(config, _now())                   # closed market without a flag: exit 2 before any setup
    running = await asyncio.to_thread(check_app, config, app_probe)
    if running:
        print("\n" + "!" * 78 + f"\nWARNING: a Bullward backend is running at {running}. --allow-app-running was given:"
              "\nthis run opens a second Schwab stream login, which can kick the app's stream (or this one), and"
              "\nboth processes may refresh schwab-token.json.\n" + "!" * 78 + "\n", flush=True)
    verifier = LiveVerifier(config, **options)
    verifier.app_running = running
    loop = asyncio.get_running_loop()
    installed = []
    if install_signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(sig, verifier.request_stop, f"signal:{sig.name}")
                installed.append(sig)
    watchdog = None
    try:
        hard = config.minutes * 60 + config.grace_seconds + 60
        if config.wait_for_open:
            start, _ = plan_start(config, _now())
            hard += max(0.0, (start - _now()).total_seconds())
        watchdog = threading.Timer(hard, _hard_exit, args=(config.out,))
        watchdog.daemon = True
        watchdog.start()
        with redacted_logging(verifier.secrets):
            report = await verifier.run()
    finally:
        if watchdog is not None:
            watchdog.cancel()
        for sig in installed:
            with suppress(Exception):
                loop.remove_signal_handler(sig)
    # Token values can rotate during the run: redact the ones known at the start and at the end.
    secrets = sorted(set(verifier._secrets) | set(secret_values()), key=len, reverse=True)
    verifier.report_paths = write_report(report, config.out, secrets)
    return report["exit_code"], report


def _hard_exit(out: Path):
    """Last resort when finalization hangs past the hard limit: write a minimal failing report and exit."""
    with suppress(Exception):
        write_report({"tool": "live_verify", "version": VERSION, "verdict": "fail", "exit_code": EXIT_FAIL,
                      "findings": [{"severity": "fail", "code": "hard_time_limit",
                                    "message": "The process exceeded the hard time limit and was terminated."}],
                      "window": {"started_at": None, "ended_at": None, "planned_minutes": None, "actual_seconds": None,
                                 "stopped_by": "watchdog", "market_open_at_start": None, "closed_market_mode": None},
                      "config": {"symbols": [], "interval": "-", "horizon": "-", "strategy": "-", "short": 0, "long": 0,
                                 "risk_pct": 0.0, "mode": "-", "minutes": 0, "engine_versions": {}},
                      "metrics": {"quotes": {}, "candles": {}, "engine": {}, "stream": None,
                                  "latency_ms": {"candle_end_to_decision": {"count": 0}, "full_pass": {}},
                                  "invariants": {}, "failure_handling": {}, "safety": {}}}, out)
    os._exit(EXIT_FAIL)


def main(argv=None, **options) -> int:
    """CLI. ``options`` pass through to run_verification (tests: after_pass, feed_factory, app_probe)."""
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    cache = SecretCache()
    try:
        config = config_from_args(args)
        code, report = asyncio.run(run_verification(config, **options))
    except EnvironmentProblem as problem:
        print(cache.redact(f"live_verify: {problem}"), flush=True)
        return EXIT_USAGE
    lines = [f"live_verify: {report['verdict']} ({len(report['findings'])} finding(s)); report {config.out} and "
             f"{config.out.with_suffix('.md')}"]
    lines += [f"  [{f['severity']}] {f['code']}: {f['message']}" for f in report["findings"] if f["severity"] != "info"]
    for line in lines:
        print(cache.redact(line), flush=True)
    return code
