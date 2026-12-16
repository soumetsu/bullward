"""Pick the real-time data source (Schwab or Webull) per request, with a stated reason when falling back.

Tier 1 safe: pure in-memory state, no network, no LLM, no SQLite. Every check is local (the Schwab token
state comes from SchwabClient.state(), which reads the token file once and then uses memory), so the
resolver can run on the event loop. Locks guard only in-memory dicts and are never held across an await.

Modes (INVEST_DATA_SOURCE, default auto; a per-request override wins):
  auto    Schwab when it is configured, authorized and not cooling down after a failure; else Webull.
  schwab  Schwab only. Callers surface Schwab errors instead of falling back (explicit choice).
  webull  Webull only.

Fallback reasons (stable codes for responses and logs):
  unconfigured   SCHWAB_CLIENT_ID / SCHWAB_CLIENT_SECRET are not set
  unauthorized   Schwab needs a browser login
  expired        the 7-day refresh token expired or was rejected
  rate_limited   Schwab answered 429 or the local 120/min budget is used up (cooldown)
  stale          the Schwab stream went silent or a Schwab quote was too old (cooldown)
  unavailable    a Schwab request failed for another reason (cooldown)
  rejected       Schwab rejected this request (400/403/404, e.g. no chain for the symbol); no cooldown
  no_loop        a synchronous caller has no event loop bridge (tests, CLI); Webull is used
  override       Webull was chosen explicitly (setting or request)

Webull stays the venue for accounts, sandbox orders and REST fallback; this module only decides market data.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Awaitable, Callable

from .settings import setting

log = logging.getLogger("bullward.data_source")

MODES = ("auto", "schwab", "webull")
SCHWAB, WEBULL = "schwab", "webull"
LABELS = {SCHWAB: "Schwab", WEBULL: "Webull"}
REASONS = ("unconfigured", "unauthorized", "expired", "rate_limited", "stale", "unavailable", "rejected", "no_loop",
           "override")
COOLDOWN_SECONDS = {"rate_limited": 30.0, "stale": 15.0, "unavailable": 20.0}
_STATE_REASONS = {"unconfigured": "unconfigured", "needs_login": "unauthorized", "expired": "expired"}
BRIDGE_TIMEOUT = 8.0


@dataclass(frozen=True)
class Choice:
    source: str                 # "schwab" or "webull"
    requested: str              # "auto", "schwab" or "webull"
    reason: str | None = None   # fallback reason code when Schwab was wanted but Webull serves
    strict: bool = False        # explicit choice: surface errors, do not fall back

    @property
    def label(self) -> str:
        return LABELS[self.source]

    def fallback(self, reason: str) -> "Choice":
        return Choice(WEBULL, self.requested, reason, False)

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "label": self.label}


def configured_mode() -> str:
    value = (setting("INVEST_DATA_SOURCE") or "auto").strip().lower()
    if value not in MODES:
        log.warning("INVEST_DATA_SOURCE must be auto, schwab or webull; using auto.")
        return "auto"
    return value


class Resolver:
    def __init__(self, *, clock=time.monotonic, client_factory: Callable[[], Any] | None = None):
        self.clock = clock
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._cooldown: tuple[str, float] | None = None   # (reason, until)
        self._last_reason: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # ----- Schwab state (local only)

    def _client(self):
        if self._client_factory is not None:
            return self._client_factory()
        from . import schwab
        return schwab.get_client()

    def schwab_state(self) -> str:
        """unconfigured / needs_login / ok / expiring / expired. Local: no network."""
        try:
            return self._client().state()
        except Exception:
            return "unconfigured"

    def cooldown(self) -> tuple[str, float] | None:
        with self._lock:
            if self._cooldown and self.clock() >= self._cooldown[1]:
                self._cooldown = None
            return self._cooldown

    def schwab_blocker(self) -> str | None:
        """Why Schwab cannot serve right now (a reason code), or None when it can."""
        reason = _STATE_REASONS.get(self.schwab_state())
        if reason:
            return reason
        cooling = self.cooldown()
        return cooling[0] if cooling else None

    def schwab_usable(self) -> bool:
        return configured_mode() != WEBULL and self.schwab_blocker() is None

    # ----- choice

    def choose(self, override: str | None = None) -> Choice:
        requested = (override or configured_mode()).lower()
        if requested not in MODES:
            raise ValueError("source must be auto, schwab or webull.")
        if requested == WEBULL:
            return Choice(WEBULL, requested, "override" if override or configured_mode() == WEBULL else None, True)
        if requested == SCHWAB:
            return Choice(SCHWAB, requested, None, True)
        blocker = self.schwab_blocker()
        choice = Choice(SCHWAB, requested) if blocker is None else Choice(WEBULL, requested, blocker)
        self._note_choice(choice)
        return choice

    def _note_choice(self, choice: Choice) -> None:
        with self._lock:
            changed = choice.reason != self._last_reason
            self._last_reason = choice.reason
        if changed:
            if choice.reason:
                log.warning("Market data falls back to Webull (%s).", choice.reason)
            else:
                log.info("Market data uses Schwab.")

    # ----- failures

    def note_failure(self, error: BaseException | str) -> str:
        """Record a Schwab failure; returns the reason code. Cooldown reasons pause Schwab briefly."""
        reason = error if isinstance(error, str) else classify(error)
        seconds = COOLDOWN_SECONDS.get(reason)
        if seconds:
            with self._lock:
                self._cooldown = (reason, self.clock() + seconds)
        return reason

    def note_success(self) -> None:
        with self._lock:
            self._cooldown = None

    def status(self) -> dict:
        cooling = self.cooldown()
        mode = configured_mode()
        choice = self.choose() if mode == "auto" else Choice(mode, mode, "override" if mode == WEBULL else None)
        return {"mode": mode, "source": choice.source, "label": choice.label, "reason": choice.reason,
                "schwab_state": self.schwab_state(),
                "cooldown": ({"reason": cooling[0], "seconds_left": round(max(0.0, cooling[1] - self.clock()), 1)}
                             if cooling else None)}

    # ----- sync bridge (worker threads -> the app event loop that owns the pooled Schwab client)

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    def run_sync(self, factory: Callable[[], Awaitable[Any]], timeout: float = BRIDGE_TIMEOUT):
        """Run an async Schwab call from a worker thread on the bound app loop. Raises BridgeUnavailable when
        no loop is bound or the caller is on that loop (blocking it would deadlock)."""
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            raise BridgeUnavailable("no_loop")
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None  # no loop in this thread: the expected case
        if current is loop:
            raise BridgeUnavailable("no_loop")
        future = asyncio.run_coroutine_threadsafe(factory(), loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise


class BridgeUnavailable(Exception):
    pass


def classify(error: BaseException) -> str:
    """SchwabError / stream errors -> reason code."""
    from . import schwab
    if isinstance(error, BridgeUnavailable):
        return "no_loop"
    if isinstance(error, schwab.SchwabError):
        if error.status == 429:
            return "rate_limited"
        if error.status == 401:
            text = str(error).lower()
            return "expired" if "expired" in text else "unauthorized"
        if error.status in (400, 403, 404):
            return "rejected"
    if "stale" in str(error).lower():
        return "stale"
    return "unavailable"


def quote_age_ms(rows, now_ms: int | None = None) -> int | None:
    """Median age (now minus quote time) of rows carrying quote_time_ms (or time). None when none do."""
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    ages = sorted(now_ms - int(t) for r in rows
                  if isinstance(r, dict) and (t := r.get("quote_time_ms") or r.get("time")) and int(t) > 0)
    if not ages:
        return None
    middle = len(ages) // 2
    return ages[middle] if len(ages) % 2 else (ages[middle - 1] + ages[middle]) // 2


_resolver = Resolver()


def get_resolver() -> Resolver:
    return _resolver


def set_resolver(resolver: Resolver | None) -> None:
    """Test hook."""
    global _resolver
    _resolver = resolver or Resolver()


def choose(override: str | None = None) -> Choice:
    return _resolver.choose(override)


def schwab_usable() -> bool:
    return _resolver.schwab_usable()
