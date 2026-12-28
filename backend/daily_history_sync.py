"""Automated out-of-band Schwab daily history sync for Multi-Sleeve and daily automation runs.

Tier 2 / out-of-band only: never runs inside the Tier 1 loop, never holds SQLite locks across network
awaits, and never places orders. Keeps ``history_bars`` (interval='1d', source='schwab') populated and
current for every active Multi-Sleeve run (universe symbols, held symbols, SPY, sector ETFs and
defensive ETFs) and any active daily/swing/auto-horizon run.

Syncing is anchored to the latest settled trading session (via ``history.completion_cutoff`` and the
exchange calendar), verifies that the latest settled close actually landed in ``history_bars`` (so a
truncated Schwab response is repaired with backoff instead of permanently hidden by ``history_coverage``),
and respects Schwab rate/auth backoff. Set ``BULLWARD_DAILY_HISTORY_SYNC=0`` to disable the loop.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time

from . import history, multi_sleeve, paper_automation as pa, risk as risk_rules, schwab, universe, venues
from .automation_engine import DAILY_LATEST, active_runs
from .database import BUSY_TIMEOUT_MS
from .observations import DEFAULT_DB_PATH
from .paper import MAX_DECISION_AGE, stamp
from .run_pause import next_open, previous_sessions
from .settings import setting
from .timeframes import session_bounds, trading_bounds

log = logging.getLogger(__name__)

ENABLE_NAME = "BULLWARD_DAILY_HISTORY_SYNC"
LOOKBACK_DAYS = 420                # calendar days (~285-290 trading sessions; Multi-Sleeve reads up to 263)
PACE_SECONDS = 0.5                 # gentle spacing per Schwab request to leave headroom for quotes/orders
MAX_PACE_SECONDS = 5.0
IDLE_SECONDS = 900.0               # 15 min check when caught up (picks up settled bars after ~19:00 ET)
RETRY_SECONDS = 60.0               # retry cadence when symbols remain in cooldown or gaps are pending
RATE_LIMIT_BACKOFF_SECONDS = 60.0
PROVIDER_ERROR_BACKOFF_SECONDS = 120.0
UNAVAILABLE_BACKOFF_SECONDS = 300.0
RETRY_COOLDOWN_SECONDS = 300.0     # initial per-symbol cooldown after error/incomplete response (doubles up to 1h)
MAX_RETRY_COOLDOWN_SECONDS = 3600.0
MAX_COOLDOWNS = 2048

# Minimum distinct regular daily sessions needed per role in Multi-Sleeve calculations.
_MIN_DEFENSIVE_BARS = multi_sleeve.MIN_DEFENSIVE_BARS
_MIN_SPY_BARS = 21                 # 20-session realized volatility needs 21 closes
_MIN_SECTOR_BARS = 26              # 5-day residual z-score needs >= 26 common sessions
_MIN_UNIVERSE_BARS = 68            # 63-session momentum window + 5-session skip

_WAKE_LOCK = threading.Lock()
_WAKE_TARGETS: list[tuple[asyncio.AbstractEventLoop, asyncio.Event, list[bool]]] = []


def _reader(db_path: Path):
    connection = sqlite3.connect(
        Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000,
    )
    connection.row_factory = sqlite3.Row
    return closing(connection)


def wake(*, clear_auth_backoff: bool = False) -> None:
    """Thread-safe, non-blocking nudge so the running daily history loop checks immediately.

    ``clear_auth_backoff=True`` (used after a fresh Schwab login) lifts any active unauthorized/unconfigured
    wait; ordinary wakes (e.g. starting a run) still honor active rate-limit and provider-outage backoffs.
    """
    with _WAKE_LOCK:
        targets = list(_WAKE_TARGETS)
    for loop, event, flags in targets:
        try:
            if not loop.is_closed():
                if clear_auth_backoff:
                    flags[0] = True
                loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass


def _register_wake(loop: asyncio.AbstractEventLoop, event: asyncio.Event, flags: list[bool]) -> None:
    with _WAKE_LOCK:
        _WAKE_TARGETS.append((loop, event, flags))


def _unregister_wake(loop: asyncio.AbstractEventLoop, event: asyncio.Event, flags: list[bool]) -> None:
    with _WAKE_LOCK:
        try:
            _WAKE_TARGETS.remove((loop, event, flags))
        except ValueError:
            pass


def latest_settled_session_date(now: datetime | None = None) -> date | None:
    """Most recent regular trading session whose daily bar is settled per ``history.completion_cutoff``."""
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    now_ms = int(now_utc.timestamp() * 1000)
    cutoff_ms = history.completion_cutoff("1d", now_ms)
    day = history._et(cutoff_ms - 1).date()
    for _ in range(30):
        if session_bounds(day) is not None:
            return day
        day -= timedelta(days=1)
    return None


def sync_window(now: datetime | None = None) -> tuple[date, int, int] | None:
    """``(latest_settled_day, start_ms, target_end_ms)`` for daily history sync, or None if calendar unavailable."""
    latest = latest_settled_session_date(now)
    if latest is None:
        return None
    start_ms = history._midnight_et_ms(latest - timedelta(days=LOOKBACK_DAYS))
    target_end_ms = history._midnight_et_ms(latest + timedelta(days=1))
    return latest, start_ms, target_end_ms


def _multi_sleeve_symbol_sets(connection, run) -> tuple[list[str], list[str], set[str]]:
    """``(universe_symbols, reference_symbols, defensive_set)`` for one Multi-Sleeve run."""
    run_id = run["id"]
    cfg = pa._settings(connection, run_id) or {}
    level = pa.risk_level(connection, run["book"]) if venues.exists(connection, "paper_risk") else "balanced"
    config = multi_sleeve.resolve_config(level, dict(cfg.get("risk_overrides") or {}))
    held = [
        r[0] for r in connection.execute(
            "SELECT DISTINCT symbol FROM automation_positions WHERE run=? "
            "AND status IN ('pending','open','exiting','error','unresolved_exit')",
            (run_id,),
        )
    ] if venues.exists(connection, "automation_positions") else []
    members = [
        r[0] for r in connection.execute("SELECT ticker FROM run_symbols WHERE run=? ORDER BY rowid", (run_id,))
    ] if venues.exists(connection, "run_symbols") else []
    uni = list(dict.fromkeys([*held, *(members or [run["symbol"]])]))
    defensive_set = set(config.defensive_etfs)
    refs = list(dict.fromkeys(["SPY", *config.defensive_etfs, *universe.SECTOR_ETFS]))
    return uni, refs, defensive_set


def required_daily_symbols(db_path: Path) -> list[str]:
    """Deduplicated, priority-ordered symbols that need Schwab ``1d`` history for active live paper runs."""
    db_path = Path(db_path)
    if not db_path.exists():
        return []
    runs = active_runs(db_path, include_paused=True)
    if not runs:
        return []
    ordered: list[str] = []
    seen: set[str] = set()

    def add(symbols):
        for symbol in symbols:
            if symbol and symbol not in seen:
                seen.add(symbol)
                ordered.append(symbol)

    with _reader(db_path) as connection:
        for run in runs:
            if run.get("horizon") == pa.MULTI_SLEEVE:
                uni, refs, _ = _multi_sleeve_symbol_sets(connection, run)
                # Reference ETFs (SPY, defensive, sectors) and held positions come first.
                add(refs)
                add(run.get("held_symbols") or ())
                add(uni)
            elif (run.get("interval") == "1d"
                  or run.get("horizon") == "swing"
                  or run.get("horizon_mode") == "auto"):
                add(run.get("held_symbols") or ())
                add(run.get("symbols") or ())
    return ordered


def _has_bar_for_day(connection, symbol: str, day: date) -> bool:
    """Bounded PK seek checking whether a regular Schwab ``1d`` bar exists on ``day`` (Eastern)."""
    if not venues.exists(connection, "history_bars"):
        return False
    lo = history._midnight_et_ms(day)
    hi = history._midnight_et_ms(day + timedelta(days=1))
    row = connection.execute(
        """SELECT 1 FROM history_bars
           WHERE symbol=? AND interval='1d' AND source='schwab' AND session='regular'
             AND ts_ms>=? AND ts_ms<? LIMIT 1""",
        (symbol, lo, hi),
    ).fetchone()
    return row is not None


def _has_bar_for_day_db(db_path: Path, symbol: str, day: date) -> bool:
    with _reader(db_path) as connection:
        return _has_bar_for_day(connection, symbol, day)


def symbol_sync_mode(db_path: Path, symbol: str, start_ms: int, target_end_ms: int, latest_day: date | None = None) -> str | None:
    """Return ``'gaps'`` when coverage has missing sessions, ``'refresh_latest'`` when coverage claims the
    latest settled day but ``history_bars`` lacks it (truncated response repair), or ``None`` when ready."""
    with _reader(db_path) as connection:
        if not venues.exists(connection, "history_coverage") or not venues.exists(connection, "history_bars"):
            return None
        has_latest = _has_bar_for_day(connection, symbol, latest_day) if latest_day is not None else True
    gaps = history.missing_ranges(db_path, symbol, "1d", "schwab", start_ms, target_end_ms)
    if any(history.expected_regular_starts("1d", lo, hi) for lo, hi in gaps):
        return "gaps"
    if latest_day is not None and not has_latest:
        return "refresh_latest"
    return None


def symbol_needs_sync(db_path: Path, symbol: str, start_ms: int, target_end_ms: int, latest_day: date | None = None) -> bool:
    """True when ``symbol`` needs a Schwab ``1d`` fetch (either uncovered sessions or missing latest close)."""
    return symbol_sync_mode(db_path, symbol, start_ms, target_end_ms, latest_day) is not None


def _min_bars_for(symbol: str, defensive_set: set[str], *, as_reference: bool = False) -> int:
    if symbol in defensive_set:
        return _MIN_DEFENSIVE_BARS
    if as_reference:
        return _MIN_SPY_BARS if symbol == "SPY" else _MIN_SECTOR_BARS
    return _MIN_UNIVERSE_BARS


def _bar_readiness(connection, symbol: str, prior_day: date, prior_closed: datetime, min_bars: int) -> bool:
    """Bounded PK read verifying ``symbol`` has >= ``min_bars`` distinct regular ``1d`` sessions through ``prior_day``."""
    closed_ms = risk_rules.to_ms(prior_closed)
    rows = connection.execute(
        """SELECT ts_ms FROM history_bars
           WHERE symbol=? AND interval='1d' AND source='schwab' AND session='regular' AND ts_ms<=?
           ORDER BY ts_ms DESC LIMIT 263""",
        (symbol, closed_ms),
    ).fetchall()
    if not rows:
        return False
    distinct_days = {
        risk_rules.to_eastern(datetime.fromtimestamp(row[0] / 1000, UTC)).date()
        for row in rows
    }
    return prior_day in distinct_days and len(distinct_days) >= min_bars


def _intended_prior_session(now_utc: datetime) -> tuple[datetime, datetime] | None:
    """Most recently completed regular session (``(opened, closed)``): today once closed, else previous session."""
    bounds = trading_bounds(now_utc, "RTH")
    if bounds and now_utc >= bounds[1]:
        return bounds
    prior = previous_sessions(now_utc)
    return prior[0] if prior else None


def multi_sleeve_readiness(connection, run, now: datetime | None = None) -> dict:
    """Read-only Multi-Sleeve schedule and cached Schwab ``1d`` history readiness for ``automation_state``."""
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    uni, refs, defensive_set = _multi_sleeve_symbol_sets(connection, run)
    prior_session = _intended_prior_session(now_utc)
    prior_opened, prior_closed = prior_session if prior_session else (None, None)
    prior_day = risk_rules.to_eastern(prior_closed).date() if prior_closed else None

    has_bars = venues.exists(connection, "history_bars")
    missing_uni, missing_refs = [], []
    if prior_day and prior_closed and has_bars:
        for symbol in uni:
            need = _min_bars_for(symbol, defensive_set, as_reference=False)
            if not _bar_readiness(connection, symbol, prior_day, prior_closed, need):
                missing_uni.append(symbol)
        for symbol in refs:
            need = _min_bars_for(symbol, defensive_set, as_reference=True)
            if not _bar_readiness(connection, symbol, prior_day, prior_closed, need):
                missing_refs.append(symbol)
    else:
        missing_uni = list(uni)
        missing_refs = list(refs)

    # Check whether today's regular open already evaluated its prior session.
    today_prior = previous_sessions(now_utc)
    today_prior_opened = today_prior[0][0] if today_prior else None
    evaluated_today = False
    if today_prior_opened is not None and venues.exists(connection, "paper_automation_jobs"):
        candle = today_prior_opened.strftime("%Y-%m-%dT%H:%M:%SZ")
        marker = pa.MULTI_SLEEVE_STRATEGY + "-allocation"
        evaluated_today = connection.execute(
            """SELECT 1 FROM paper_automation_jobs
               WHERE book=? AND strategy=? AND symbol=? AND interval='1d' AND candle=? LIMIT 1""",
            (run["book"], marker, run["symbol"], candle),
        ).fetchone() is not None

    next_allocation_at = None
    if run["enabled"] and not pa.paused(run):
        bounds = trading_bounds(now_utc, "RTH")
        if bounds:
            open_at, close_at = bounds
            eligible_today = (
                not evaluated_today
                and now_utc < open_at + MAX_DECISION_AGE
                and stamp(open_at) > pa.run_floor(run)
            )
            if eligible_today:
                next_allocation_at = stamp(open_at + DAILY_LATEST)
            else:
                nxt = next_open(close_at)
                next_allocation_at = stamp(nxt + DAILY_LATEST) if nxt is not None else None
        else:
            nxt = next_open(now_utc)
            next_allocation_at = stamp(nxt + DAILY_LATEST) if nxt is not None else None

    return {
        "as_of": prior_day.isoformat() if prior_day else None,
        "evaluated_today": evaluated_today,
        "next_allocation_at": next_allocation_at,
        "daily_history": {
            "ready": len(uni) - len(missing_uni),
            "total": len(uni),
            "missing": missing_uni,
            "references_ready": len(refs) - len(missing_refs),
            "references_total": len(refs),
            "references_missing": missing_refs,
        },
    }


def _cooldown_until(entry) -> float:
    return entry[0] if isinstance(entry, tuple) else float(entry)


def _record_cooldown(cooldowns: dict, key: tuple, now_mono: float) -> float:
    prev = cooldowns.get(key)
    failures = (prev[1] + 1) if isinstance(prev, tuple) else (1 if prev is not None else 0)
    span = min(MAX_RETRY_COOLDOWN_SECONDS, RETRY_COOLDOWN_SECONDS * (2 ** min(failures, 4)))
    until = now_mono + span
    cooldowns[key] = (until, failures)
    return until


def _prune_cooldowns(cooldowns: dict, current_target: int, now_mono: float) -> None:
    stale = [key for key, entry in cooldowns.items() if key[1] != current_target]
    for key in stale:
        cooldowns.pop(key, None)
    if len(cooldowns) > MAX_COOLDOWNS:
        for key in sorted(cooldowns, key=lambda k: _cooldown_until(cooldowns[k]))[: len(cooldowns) - MAX_COOLDOWNS]:
            cooldowns.pop(key, None)


def _is_provider_wide_error(rec: dict) -> bool:
    http_status = rec.get("http_status")
    message = (rec.get("message") or "").lower()
    return http_status in (500, 502, 503, 504) or "token" in message


async def sync_once(
    db_path: Path,
    *,
    now: datetime | None = None,
    schwab_client=None,
    get_history_fn=None,
    pace_seconds: float = PACE_SECONDS,
    cooldowns: dict | None = None,
    clock=time.monotonic,
) -> dict:
    """Run one bounded pass filling missing Schwab ``1d`` history for all active daily/Multi-Sleeve runs."""
    db_path = Path(db_path)
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    now_ms = int(now_utc.timestamp() * 1000)
    window = sync_window(now_utc)
    if window is None:
        return {"status": "idle", "as_of": None, "total": 0, "already_cached": 0,
                "synced": 0, "failed": 0, "remaining": 0, "bars_fetched": 0}
    latest_day, start_ms, target_end_ms = window
    latest_day_ms = history._midnight_et_ms(latest_day)
    symbols = await asyncio.to_thread(required_daily_symbols, db_path)
    summary = {
        "status": "ok",
        "as_of": latest_day.isoformat(),
        "total": len(symbols),
        "already_cached": 0,
        "synced": 0,
        "failed": 0,
        "remaining": 0,
        "bars_fetched": 0,
    }
    if not symbols:
        summary["status"] = "idle"
        return summary

    def _schema_ready() -> bool:
        with _reader(db_path) as connection:
            return venues.exists(connection, "history_coverage") and venues.exists(connection, "history_bars")

    if not await asyncio.to_thread(_schema_ready):
        summary["status"] = "schema_missing"
        summary["remaining"] = len(symbols)
        return summary

    fetch_fn = get_history_fn or history.get_history
    cooldown_map = cooldowns if cooldowns is not None else {}
    _prune_cooldowns(cooldown_map, target_end_ms, clock())

    # Up-front auth/config check when using a real Schwab client so we never loop through 37 symbols logged out.
    if get_history_fn is None:
        client = schwab_client or schwab.get_client()
        state = client.state()
        if state not in ("ok", "expiring"):
            summary["status"] = "unconfigured" if state == "unconfigured" else "unauthorized"
            summary["remaining"] = len(symbols)
            return summary

    consecutive_errors = 0
    for index, symbol in enumerate(symbols):
        key = (symbol, target_end_ms)
        if key in cooldown_map and _cooldown_until(cooldown_map[key]) > clock():
            summary["remaining"] += 1
            continue
        mode = await asyncio.to_thread(symbol_sync_mode, db_path, symbol, start_ms, target_end_ms, latest_day)
        if mode is None:
            summary["already_cached"] += 1
            cooldown_map.pop(key, None)
            continue

        fetch_start = latest_day_ms if mode == "refresh_latest" else start_ms
        refresh = mode == "refresh_latest"
        try:
            result = await fetch_fn(
                symbol, "1d", fetch_start, target_end_ms, source="schwab",
                db_path=db_path, refresh=refresh, now=now_ms, schwab_client=schwab_client,
            )
        except Exception as exc:
            log.warning("Daily history sync failed for %s: %s", symbol, type(exc).__name__)
            _record_cooldown(cooldown_map, key, clock())
            summary["failed"] += 1
            consecutive_errors += 1
            if consecutive_errors >= 2:
                summary["status"] = "provider_error"
                summary["remaining"] += len(symbols) - index
                break
            summary["remaining"] += 1
            continue

        rec = ((result or {}).get("sources") or {}).get("schwab") or {}
        rec_status = rec.get("status") or ""
        requests_made = int(rec.get("requests") or 0)
        summary["bars_fetched"] += int(rec.get("bars_fetched") or 0)

        if rec_status in ("unconfigured", "unauthorized", "rate_limited"):
            summary["status"] = rec_status
            summary["remaining"] += len(symbols) - index
            log.warning("Daily history sync paused (%s) with %d symbol(s) remaining.",
                        rec_status, summary["remaining"])
            break

        if rec_status == "error":
            _record_cooldown(cooldown_map, key, clock())
            summary["failed"] += 1
            consecutive_errors += 1
            if _is_provider_wide_error(rec) or consecutive_errors >= 2:
                summary["status"] = "provider_error"
                summary["remaining"] += len(symbols) - index
                log.warning("Daily history sync paused after Schwab error for %s (%s); %d symbol(s) remaining.",
                            symbol, rec.get("message") or "error", summary["remaining"])
                break
            summary["remaining"] += 1
            log.warning("Daily history sync deferred for %s (%s).", symbol, rec.get("message") or "error")
            continue

        consecutive_errors = 0
        # Verify the latest settled close actually landed in history_bars (protects against truncated responses).
        landed = await asyncio.to_thread(_has_bar_for_day_db, db_path, symbol, latest_day)
        if not landed:
            _record_cooldown(cooldown_map, key, clock())
            summary["failed"] += 1
            summary["remaining"] += 1
            log.warning("Daily history sync for %s did not return %s close; cooling down before retry.",
                        symbol, summary["as_of"])
        else:
            cooldown_map.pop(key, None)
            summary["synced"] += 1

        if requests_made > 0 and pace_seconds > 0 and index + 1 < len(symbols):
            await asyncio.sleep(min(MAX_PACE_SECONDS, pace_seconds * requests_made))

    if summary["synced"] or summary["failed"]:
        log.info(
            "Daily history sync (%s): %d synced (%d bars), %d cached, %d failed, %d remaining (status=%s).",
            summary["as_of"], summary["synced"], summary["bars_fetched"],
            summary["already_cached"], summary["failed"], summary["remaining"], summary["status"],
        )
    return summary


async def run(
    db_path: Path,
    *,
    idle_seconds: float = IDLE_SECONDS,
    retry_seconds: float = RETRY_SECONDS,
    pace_seconds: float = PACE_SECONDS,
    rate_limit_backoff: float = RATE_LIMIT_BACKOFF_SECONDS,
    provider_error_backoff: float = PROVIDER_ERROR_BACKOFF_SECONDS,
    unavailable_backoff: float = UNAVAILABLE_BACKOFF_SECONDS,
    schwab_client=None,
    get_history_fn=None,
    clock=time.monotonic,
) -> None:
    """Long-running backend task (main.py lifespan) that keeps daily history synced automatically."""
    if setting(ENABLE_NAME).strip() == "0":
        return
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    clear_auth = [False]
    cooldowns: dict = {}
    provider_backoff_until = 0.0
    auth_backoff_until = 0.0
    _register_wake(loop, event, clear_auth)
    try:
        while True:
            event.clear()
            now_mono = clock()
            if clear_auth[0]:
                clear_auth[0] = False
                auth_backoff_until = 0.0
            wait_provider = provider_backoff_until - now_mono
            wait_auth = auth_backoff_until - now_mono
            if wait_provider > 0 or wait_auth > 0:
                delay = max(wait_provider, wait_auth)
            else:
                delay = idle_seconds
                try:
                    result = await sync_once(
                        db_path, schwab_client=schwab_client, get_history_fn=get_history_fn,
                        pace_seconds=pace_seconds, cooldowns=cooldowns, clock=clock,
                    )
                    status = result.get("status")
                    now_mono = clock()
                    if status in ("unconfigured", "unauthorized"):
                        auth_backoff_until = now_mono + unavailable_backoff
                        delay = unavailable_backoff
                    elif status == "rate_limited":
                        provider_backoff_until = now_mono + rate_limit_backoff
                        delay = rate_limit_backoff
                    elif status == "provider_error":
                        provider_backoff_until = now_mono + provider_error_backoff
                        delay = provider_error_backoff
                    elif result.get("remaining", 0) > 0:
                        soonest = min((_cooldown_until(v) for v in cooldowns.values()), default=now_mono + retry_seconds) - now_mono
                        delay = min(idle_seconds, max(retry_seconds, soonest))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Daily history sync pass failed")
                    provider_backoff_until = clock() + retry_seconds
                    delay = retry_seconds
            try:
                await asyncio.wait_for(event.wait(), timeout=max(0.01, delay))
            except TimeoutError:
                pass
    finally:
        _unregister_wake(loop, event, clear_auth)


def _configured_backend_ports() -> list[int]:
    ports = []
    meta = Path(__file__).resolve().parents[1] / ".bullward-local" / "backend.json"
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        if isinstance(data.get("port"), int) and 1 <= data["port"] <= 65535:
            ports.append(data["port"])
    except (OSError, ValueError):
        pass
    env_port = os.environ.get("INVEST_BACKEND_PORT") or os.environ.get("BULLWARD_BACKEND_PORT")
    try:
        if env_port and 1 <= int(env_port) <= 65535:
            ports.append(int(env_port))
    except ValueError:
        pass
    ports.append(8001)
    return list(dict.fromkeys(ports))


def _running_backend_port(host: str = "127.0.0.1") -> int | None:
    """Cross-platform TCP probe over configured/default local ports (never signals a PID)."""
    for port in _configured_backend_ports():
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return port
        except OSError:
            continue
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="One-shot Schwab 1d history sync for active automation runs.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite observations database path.")
    parser.add_argument("--pace", type=float, default=PACE_SECONDS, help="Seconds between Schwab requests.")
    parser.add_argument("--force", action="store_true", help="Run even if a local backend is listening.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not args.force and (port := _running_backend_port()) is not None:
        print(
            f"Refusing standalone sync while the local Bullward backend is running on 127.0.0.1:{port} "
            "(the backend runs daily_history_sync automatically and owns Schwab's rate/token budget). "
            "Stop the backend or pass --force.",
            file=sys.stderr,
        )
        sys.exit(2)
    result = asyncio.run(sync_once(args.db, pace_seconds=args.pace))
    print(result)


if __name__ == "__main__":
    main()
