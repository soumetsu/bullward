"""Recorded option quotes (Prompt 101): a five-minute Schwab recorder, licensed CSV imports and coverage.

Out of band only. ``run`` is a lifespan task that reads two Schwab market-data GETs (chains and quotes) through the
shared client. It never touches an account, an order, a position or a Tier 1 decision, stays off unless the existing
Schwab login is usable, and leaves most of the shared request budget free. No SQLite lock spans a network await.

What one snapshot holds: the underlying quote and, from the same response, 30-60 DTE calls and puts from about 0.20 to
0.80 delta, plus every contract the app's own selection would have picked earlier. Those picks are quoted until they
expire, so a replayed position can be marked and closed on real quotes. Delayed quotes are dropped.

Snapshots are keyed by (dataset, underlying, five-minute slot). A restart therefore resumes the current slot, never
repeats one, and never fills in a slot that has passed: it stays a visible gap.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import csv
from datetime import UTC, date, datetime, timedelta
import io
import logging
import math
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from uuid import uuid4

from . import data_source, option_chain, option_strategy, risk, schwab
from .database import BUSY_TIMEOUT_MS
from .paper import stamp, transaction
from .settings import setting
from .timeframes import EASTERN, session_bounds

log = logging.getLogger("bullward.option_history")
_importing = threading.Lock()                           # one file at a time: two could each fit under the cap, but not both

ENABLE_NAME = "BULLWARD_OPTION_HISTORY"                 # 0 turns the recorder off
CAP_NAME = "BULLWARD_OPTION_HISTORY_MAX_MB"
SCHWAB = "schwab"                                      # the recorder's dataset id
UNDERLYINGS = ("SPY", "QQQ", "NVDA", "AAPL", "MSFT", "AMD", "AMZN", "META", "GLD", "SLV")
SLOT = timedelta(minutes=5)
SLOT_MS = int(SLOT.total_seconds() * 1000)
SETTLE = timedelta(seconds=15)                          # let the first quotes of a slot arrive
SLOT_TAIL = timedelta(seconds=20)                       # start no request this close to the next slot
MIN_DTE, MAX_DTE = 30, 60                               # the multi-day sleeve's window (option_strategy)
DELTA_RANGE = (0.20, 0.80)
EXPIRIES, STRIKES_NEAR_TARGET, STRIKES_NEAR_SHORT = 4, 7, 3   # per snapshot, and per expiry and kind
LONG_DELTA, SHORT_DELTA = 0.62, 0.30                    # what select_contract and build_vertical_spread aim for
STRIKE_COUNT = 60
QUOTE_BATCH = 90
MAX_TRACKED, MAX_TRACKED_TOTAL = 120, 600
FUTURE_SKEW_MS = 2_000
REQUEST_HEADROOM = 70                                   # of 120 a minute stay free for orders, accounts and live quotes
PACE_SECONDS = 1.0
REQUEST_TIMEOUT = 25.0
RETRY_SECONDS, MAX_ATTEMPTS = 60.0, 3                   # per slot
IDLE_SECONDS = 900.0
BYTES_PER_QUOTE = 160                                   # measured row plus page overhead, rounded up
DEFAULT_CAP_MB, MIN_CAP_MB, MAX_CAP_MB = 3_072, 64, 20_480
SELECTION_SHARE = 0.9                                   # the last tenth of the cap is kept for open contracts
MIN_FREE_BYTES = 5 * 1024**3
WRITE_ROWS = 2_000                                      # quotes per write transaction, so the engine's writes never wait long

MAX_IMPORT_CHARS = 25_000_000
MAX_IMPORT_ROWS = 250_000
MAX_IMPORT_DATASETS = 20
REQUIRED = ("snapshot_time", "underlying", "underlying_bid", "underlying_ask", "underlying_time", "symbol", "bid", "ask",
            "bid_size", "ask_size", "volume", "open_interest", "quote_time")
OPTIONAL = ("underlying_last", "last", "iv", "delta", "gamma", "theta", "vega", "delayed", "quote_type")
REAL_QUOTE_TYPES = ("", "nbbo", "bbo", "quote")

QUOTE_COLUMNS = ("bid", "ask", "bid_size", "ask_size", "last", "volume", "open_interest", "iv", "delta", "gamma", "theta",
                 "vega", "quote_time_ms", "recv_ts_ms")
_INSERT_QUOTE = (f"INSERT OR IGNORE INTO option_history_quotes (snapshot_id, contract_id, {', '.join(QUOTE_COLUMNS)}) "
                 f"VALUES ({', '.join('?' * (len(QUOTE_COLUMNS) + 2))})")


class OptionHistoryError(ValueError):
    """A refused import or request. ``status`` is the HTTP status, ``rows`` the rejected file rows."""

    def __init__(self, message: str, status: int = 422, rows=()):
        super().__init__(message)
        self.status, self.rows = status, list(rows)


def reader(db_path):
    connection = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def profile_exists(db_path, profile_id: str) -> bool:
    with reader(db_path) as connection:
        return connection.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (profile_id,)).fetchone() is not None


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def moment(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def iso(ms):
    return moment(ms).strftime("%Y-%m-%dT%H:%M:%SZ") if ms else None


# ------------------------------------------------------------------------------------------- session slots

def slot_at(now: datetime):
    """(slot start, session open, session close) for a regular-session moment, else None. The last slot starts five
    minutes before the close."""
    bounds = session_bounds(now.astimezone(EASTERN).date())
    if bounds is None or not bounds[0] <= now < bounds[1]:
        return None
    return bounds[0] + ((now - bounds[0]) // SLOT) * SLOT, *bounds


def session_slots(day: date) -> int:
    bounds = session_bounds(day)
    return (bounds[1] - bounds[0]) // SLOT if bounds else 0


def sessions_between(start: date, end: date) -> list[date]:
    return [d for n in range((end - start).days + 1) if session_bounds(d := start + timedelta(days=n))]


def _next_capture(now: datetime) -> datetime:
    """When the next slot can be captured."""
    current = slot_at(now)
    if current and current[0] + SLOT < current[2]:
        return current[0] + SLOT + SETTLE
    day = now.astimezone(EASTERN).date()
    for offset in range(15):
        bounds = session_bounds(day + timedelta(days=offset))
        if bounds and bounds[0] > now:
            return bounds[0] + SETTLE
    return now + timedelta(seconds=IDLE_SECONDS)


# ------------------------------------------------------------------------------------------- selection (shared with replay)

def dte(expiry: str, now: datetime) -> int:
    return (date.fromisoformat(expiry) - now.astimezone(EASTERN).date()).days


def near_the_money(contracts, now: datetime) -> list[dict]:
    """The bounded candidate set of one snapshot: the expiries nearest 45 days and, for each kind, the strikes nearest
    the deltas that the long and the short leg aim for."""
    groups: dict[tuple, list] = {}
    for q in contracts:
        delta = risk._num(q.get("delta"))
        if (delta is None or not DELTA_RANGE[0] <= abs(delta) <= DELTA_RANGE[1] or (delta > 0) != (q["kind"] == "CALL")
                or not MIN_DTE <= dte(q["expiry"], now) <= MAX_DTE):
            continue
        groups.setdefault((q["expiry"], q["kind"]), []).append((abs(delta), q))
    target = option_strategy.HORIZON_DTE_TARGETS["multi_sleeve"]["target_dte"]
    expiries = sorted({e for e, _ in groups}, key=lambda e: (abs(dte(e, now) - target), e))[:EXPIRIES]
    chosen = {}
    for (expiry, _), rows in groups.items():
        if expiry not in expiries:
            continue
        for aim, count in ((LONG_DELTA, STRIKES_NEAR_TARGET), (SHORT_DELTA, STRIKES_NEAR_SHORT)):
            for _, q in sorted(rows, key=lambda item: (abs(item[0] - aim), item[1]["strike"]))[:count]:
                chosen[q["symbol"]] = q
    return [chosen[code] for code in sorted(chosen)]


def pick_single(contracts, kind: str, spot: float, spot_time_ms: int, now: datetime):
    """(quote or None, {code: [reject codes]}) from the app's multi-day selection and entry gates."""
    quote, _, rejected = option_strategy.select_contract(
        contracts, kind, spot, now=now, spot_time_ms=spot_time_ms, multi_day_options_sleeve=True, horizon="multi_sleeve")
    return quote, rejected


def pick_vertical(contracts, kind: str, spot: float, spot_time_ms: int, now: datetime):
    """The app's debit vertical, or None. Its size is left to the caller: legs never depend on the account."""
    return option_strategy.build_vertical_spread(
        [q for q in contracts if MIN_DTE <= dte(q["expiry"], now) <= MAX_DTE], kind, spot, now=now, equity=1e9,
        risk_pct=0.01, max_position_pct=1, spot_time_ms=spot_time_ms)


def picks(contracts, spot, spot_time_ms, now) -> set[str]:
    codes = set()
    for kind in ("CALL", "PUT"):
        quote, _ = pick_single(contracts, kind, spot, spot_time_ms, now)
        if quote:
            codes.add(quote["symbol"])
        spread = pick_vertical(contracts, kind, spot, spot_time_ms, now)
        if spread:
            codes.update((spread["long_leg"], spread["short_leg"]))
    return codes


# ------------------------------------------------------------------------------------------- storage

def cap_bytes() -> int:
    try:
        megabytes = int(setting(CAP_NAME) or DEFAULT_CAP_MB)
    except ValueError:
        megabytes = DEFAULT_CAP_MB
    return min(MAX_CAP_MB, max(MIN_CAP_MB, megabytes)) * 1024**2


def used_bytes(connection) -> int:
    return connection.execute("SELECT COALESCE(SUM(quote_rows), 0) FROM option_history_datasets").fetchone()[0] * BYTES_PER_QUOTE


def _import_room(connection, db_path, quotes: int) -> bool:
    """Imports share the recorder's cap but never its last tenth: open contracts must stay recordable to their exit."""
    return used_bytes(connection) + quotes * BYTES_PER_QUOTE <= cap_bytes() * SELECTION_SHARE and _disk_free(db_path) >= MIN_FREE_BYTES


def _disk_free(db_path) -> int:
    return shutil.disk_usage(Path(db_path).resolve().parent).free


def _ready(connection) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='option_history_state'").fetchone() is not None


def _contract_id(connection, code: str, cache: dict) -> int:
    if code not in cache:
        row = connection.execute("SELECT id FROM option_history_contracts WHERE code=?", (code,)).fetchone()
        if row is None:
            info = option_chain.contract(code)
            row = connection.execute(
                "INSERT INTO option_history_contracts (code, underlying, expiry, kind, strike) VALUES (?, ?, ?, ?, ?) RETURNING id",
                (code, info["underlying"], info["expiry"], info["kind"], info["strike"])).fetchone()
        cache[code] = row[0]
    return cache[code]


def _add_quotes(connection, dataset_id, snapshot_id, rows, cache) -> int:
    values = [(snapshot_id, _contract_id(connection, q["symbol"], cache),
               *(q.get("imp_vol") if name == "iv" else q.get(name) for name in QUOTE_COLUMNS)) for q in rows]
    added = connection.executemany(_INSERT_QUOTE, values).rowcount if values else 0
    _count_quotes(connection, dataset_id, snapshot_id, added)
    return added


def _count_quotes(connection, dataset_id, snapshot_id, change: int):
    if change:
        connection.execute("UPDATE option_history_snapshots SET quotes=quotes+? WHERE id=?", (change, snapshot_id))
        connection.execute("UPDATE option_history_datasets SET quote_rows=quote_rows+? WHERE id=?", (change, dataset_id))


def _insert_snapshot(connection, dataset_id, snap) -> int | None:
    row = connection.execute(
        """INSERT INTO option_history_snapshots (dataset_id, underlying, session, slot_ms, captured_ms, spot, spot_bid, spot_ask,
               spot_time_ms, tracked, tracked_missing, dropped) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (dataset_id, underlying, slot_ms) DO NOTHING RETURNING id""",
        (dataset_id, snap["underlying"], moment(snap["slot_ms"]).astimezone(EASTERN).date().isoformat(), snap["slot_ms"],
         snap["captured_ms"], snap["spot"], snap["spot_bid"], snap["spot_ask"], snap["spot_time_ms"], snap.get("tracked", 0),
         snap.get("tracked_missing", 0), snap.get("dropped", 0))).fetchone()
    return row[0] if row else None


def _store_capture(db_path, snap, rows, selected, tracked=()) -> str | None:
    """One recorder snapshot and the contracts it adds to the tracked set, in one short write. Returns why nothing was stored.

    An import may have used the space since this slot was planned, so the cap is judged again under the write lock."""
    with transaction(db_path) as connection:
        used, cap = used_bytes(connection), cap_bytes()
        if used >= cap * SELECTION_SHARE:
            rows, selected = [q for q in rows if q["symbol"] in set(tracked)], ()
        if not rows or used >= cap:
            return "disk_cap"
        snapshot_id = _insert_snapshot(connection, SCHWAB, snap)
        if snapshot_id is None:
            return None
        cache: dict = {}
        _add_quotes(connection, SCHWAB, snapshot_id, rows, cache)
        active = "SELECT COUNT(*) FROM option_history_contracts WHERE track_until_ms>?"
        now_ms = snap["captured_ms"]
        own = connection.execute(active + " AND underlying=?", (now_ms, snap["underlying"])).fetchone()[0]
        every = connection.execute(active, (now_ms,)).fetchone()[0]
        refused = 0
        for code in sorted(selected):
            expiry = date.fromisoformat(option_chain.contract(code)["expiry"])
            until = _ms((session_bounds(expiry) or (None, risk.flatten_time(expiry)))[1])
            known = connection.execute("SELECT track_until_ms FROM option_history_contracts WHERE code=?", (code,)).fetchone()
            if known and known[0]:
                continue
            if own >= MAX_TRACKED or every >= MAX_TRACKED_TOTAL:
                refused += 1
                continue
            connection.execute("UPDATE option_history_contracts SET track_until_ms=? WHERE code=?", (until, code))
            own, every = own + 1, every + 1
        if refused:
            _gap(connection, snap["slot_ms"], snap["underlying"], "tracking_cap", now_ms)
        return None


def _gap(connection, slot_ms, underlying, reason, now_ms):
    connection.execute(
        """INSERT INTO option_history_gaps VALUES (?, ?, ?, 1, ?) ON CONFLICT (session, underlying, reason)
           DO UPDATE SET attempts=attempts+1, last_ms=excluded.last_ms""",
        (moment(slot_ms).astimezone(EASTERN).date().isoformat(), underlying, reason, now_ms))


def _record(db_path, slot_ms, status, now_ms, *, gaps=(), success=False):
    with transaction(db_path) as connection:
        for underlying, reason in gaps:
            _gap(connection, slot_ms, underlying, reason, now_ms)
        connection.execute(
            """INSERT INTO option_history_state VALUES (1, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET status=excluded.status,
               last_attempt_ms=excluded.last_attempt_ms, last_success_ms=COALESCE(excluded.last_success_ms, last_success_ms)""",
            (status, now_ms, now_ms if success else None))


def _plan_slot(db_path, slot_ms, now_ms):
    """What is left to do in this slot: (missing underlyings, {underlying: tracked codes}, disk state) or None before v23."""
    with reader(db_path) as connection:
        if not _ready(connection):
            return None
        missing = [u for u in UNDERLYINGS if not connection.execute(
            "SELECT 1 FROM option_history_snapshots WHERE dataset_id=? AND underlying=? AND slot_ms=?", (SCHWAB, u, slot_ms)).fetchone()]
        tracked = {u: [r[0] for r in connection.execute(
            "SELECT code FROM option_history_contracts WHERE underlying=? AND track_until_ms>? ORDER BY code", (u, now_ms))]
            for u in missing}
        used, cap = used_bytes(connection), cap_bytes()
    full = used >= cap or _disk_free(db_path) < MIN_FREE_BYTES
    return missing, tracked, "full" if full else "tracked_only" if used >= cap * SELECTION_SHARE else "ok"


# ------------------------------------------------------------------------------------------- Schwab capture

def _usable(q: dict, opened_ms: int, captured_ms: int) -> bool:
    """A real two-sided market observation from this session. A zero bid is a real (worthless) market."""
    stamped = q.get("quote_time_ms")
    return (not q.get("delayed") and not q.get("delay") and q.get("bid") is not None and q.get("ask") is not None
            and q["bid"] >= 0 and q["ask"] >= 0 and stamped is not None and opened_ms <= stamped <= captured_ms + FUTURE_SKEW_MS)


def _read_chain(response, received_ms):
    body = response.json()
    if not isinstance(body, dict) or str(body.get("status", "SUCCESS")).upper() != "SUCCESS":
        raise schwab.SchwabError("Schwab has no option chain for that symbol.", 404)
    chain = schwab.normalize_chain(body, count=1_000_000, received_ms=received_ms)
    underlying = body.get("underlying") or {}
    # A chain can mix real-time and delayed rows. Only a delayed underlying or chain spoils the whole snapshot.
    chain["delayed"] = bool(body.get("isDelayed")) or bool(underlying.get("delayed"))
    return chain


async def _get(client, make_request):
    """One market-data GET that leaves REQUEST_HEADROOM of the shared per-minute budget free."""
    limiter = getattr(client, "limiter", None)
    if limiter is not None and limiter.remaining <= REQUEST_HEADROOM:
        raise schwab.SchwabError("The shared Schwab request budget is needed elsewhere.", 429)
    return await asyncio.wait_for(make_request(), REQUEST_TIMEOUT)


async def _capture(db_path, client, underlying, slot, tracked, select, clock, sleep):
    """Fetch and store one underlying. Returns None, or the reason nothing was stored."""
    started, opened, _ = slot
    day = clock().astimezone(EASTERN).date()
    response = await _get(client, lambda: client.request("GET", schwab.CHAINS_PATH, params={
        "symbol": underlying, "contractType": "ALL", "includeUnderlyingQuote": "true", "strategy": "SINGLE",
        "strikeCount": str(STRIKE_COUNT), "fromDate": (day + timedelta(days=MIN_DTE)).isoformat(),
        "toDate": (day + timedelta(days=MAX_DTE)).isoformat()}))
    received_ms = _ms(clock())
    chain = await asyncio.to_thread(_read_chain, response, received_ms)
    if chain["delayed"]:
        return "delayed"
    opened_ms = _ms(opened)
    if not chain["spot_time"] or not opened_ms <= chain["spot_time"] <= received_ms + FUTURE_SKEW_MS:
        return "stale_underlying"
    by_code = {q["symbol"]: q for q in chain["contracts"] if q["underlying"] == underlying}
    absent = [code for code in tracked if code not in by_code]
    for start in range(0, len(absent), QUOTE_BATCH):
        group = absent[start:start + QUOTE_BATCH]
        await sleep(PACE_SECONDS)
        quotes = await _get(client, lambda group=group: client.quotes(group))
        by_code.update({code: option_chain.schwab_row(code, quotes[code]) for code in group if code in quotes})
    captured = clock()
    if captured >= started + SLOT:
        return "late"

    def store():
        good = {code: q for code, q in by_code.items() if _usable(q, opened_ms, _ms(captured))}
        near = near_the_money(good.values(), captured) if select else []
        rows = {q["symbol"]: q for q in near} | {code: good[code] for code in tracked if code in good}
        if not rows:
            return "no_quotes"
        selected = picks(near, chain["spot"], chain["spot_time"], captured) if near else ()
        return _store_capture(db_path, dict(
            underlying=underlying, slot_ms=_ms(started), captured_ms=_ms(captured), spot=chain["spot"],
            spot_bid=chain["spot_bid"], spot_ask=chain["spot_ask"], spot_time_ms=chain["spot_time"], tracked=len(tracked),
            tracked_missing=sum(code not in good for code in tracked), dropped=len(by_code) - len(good)), list(rows.values()), selected, tracked)
    reason = await asyncio.to_thread(store)
    await sleep(PACE_SECONDS)
    return reason


def _provider_blocker(client) -> str | None:
    """Fail closed on the local login state. No request is made to find out."""
    if data_source.configured_mode() == data_source.WEBULL:
        return "source_disabled"
    state = client.state()
    if state not in ("ok", "expiring"):
        return "unconfigured" if state == "unconfigured" else "unauthorized"
    return "rate_limited" if data_source.get_resolver().cooldown() else None


async def capture_slot(db_path, *, client=None, clock=lambda: datetime.now(UTC), sleep=asyncio.sleep) -> dict:
    """Capture whatever the current slot still lacks. Safe to call again at any time."""
    slot = slot_at(clock())
    if slot is None:
        return {"status": "closed", "captured": 0, "remaining": 0}
    slot_ms, now_ms = _ms(slot[0]), _ms(clock())
    plan = await asyncio.to_thread(_plan_slot, db_path, slot_ms, now_ms)
    if plan is None:
        return {"status": "schema_missing", "captured": 0, "remaining": len(UNDERLYINGS)}
    missing, tracked, disk = plan
    if not missing:
        return {"status": "ok", "captured": 0, "remaining": 0}
    client = client or schwab.get_client()
    status = "disk_cap" if disk == "full" else _provider_blocker(client)
    captured, gaps = 0, []
    if status:
        gaps = [(u, status) for u in missing]
    else:
        failures = 0
        for index, underlying in enumerate(missing):
            if clock() >= slot[0] + SLOT - SLOT_TAIL:
                status, reason = "late", "late"
            elif disk == "tracked_only" and not tracked[underlying]:
                gaps.append((underlying, "disk_cap"))
                continue
            else:
                try:
                    reason = await _capture(db_path, client, underlying, slot, tracked[underlying], disk == "ok", clock, sleep)
                except asyncio.CancelledError:
                    raise
                except sqlite3.Error as error:
                    log.warning("Option history could not be saved (%s).", type(error).__name__)
                    reason = "database_error"
                except Exception as error:      # noqa: BLE001 - one bad response never stops the recorder
                    code = data_source.classify(error)
                    reason = {"rate_limited": code, "expired": "unauthorized", "unauthorized": code}.get(code, "provider_error")
                    log.warning("Option snapshot for %s failed (%s, %s).", underlying, reason, type(error).__name__)
                    failures += 1
                    # Another failure in a row, or one that concerns every symbol, ends the pass.
                    if reason != "provider_error" or failures >= 3:
                        status = reason
                else:
                    failures = 0
            if reason:
                gaps.append((underlying, reason))
            else:
                captured += 1
            if status:
                gaps.extend((u, status) for u in missing[index + 1:])
                break
        status = status or ("partial" if gaps else "ok")
    await asyncio.to_thread(_record, db_path, slot_ms, status, _ms(clock()), gaps=gaps, success=captured > 0)
    return {"status": status, "captured": captured, "remaining": len(gaps)}


async def run(db_path, *, client=None, clock=lambda: datetime.now(UTC), sleep=asyncio.sleep) -> None:
    """Lifespan task: one capture per five-minute slot of every regular session, for as long as the backend runs."""
    if setting(ENABLE_NAME) == "0":
        return
    tried = (None, 0)
    while True:
        now = clock()
        slot = slot_at(now)
        result = {"status": "closed", "remaining": 0}
        if slot and now >= slot[0] + SETTLE:
            tried = (slot[0], tried[1] + 1 if tried[0] == slot[0] else 1)
            try:
                result = await capture_slot(db_path, client=client, clock=clock, sleep=sleep)
            except asyncio.CancelledError:
                raise
            except Exception:       # noqa: BLE001 - e.g. a busy database: this slot is retried, the task lives on
                log.exception("Option history pass failed")
                result = {"status": "error", "remaining": len(UNDERLYINGS)}
            now = clock()
        elif slot:
            await sleep(max(0.05, (slot[0] + SETTLE - now).total_seconds()))
            continue
        wait = (_next_capture(now) - now).total_seconds()
        if result["remaining"] and tried[1] < MAX_ATTEMPTS:
            wait = min(wait, RETRY_SECONDS)
        await sleep(min(IDLE_SECONDS, max(0.05, wait)))


# ------------------------------------------------------------------------------------------- health and coverage

def dataset(connection, dataset_id: str, profile_id: str):
    """The shared recorder dataset or one of this profile's own imports. Anything else does not exist for the caller."""
    return connection.execute("SELECT * FROM option_history_datasets WHERE id=? AND (profile_id IS NULL OR profile_id=?)",
                              (dataset_id, profile_id)).fetchone()


def datasets(db_path, profile_id: str) -> list[dict]:
    with reader(db_path) as connection:
        rows = connection.execute("""SELECT id, source, name, vendor, license_ref, quote_rows, created_at FROM option_history_datasets
                                     WHERE profile_id IS NULL OR profile_id=? ORDER BY source DESC, created_at DESC""", (profile_id,))
        return [dict(row) for row in rows]


def status(db_path, *, client=None, now: datetime | None = None) -> dict:
    """Recorder health from local state only: no network, no account details."""
    now = now or datetime.now(UTC)
    now_ms, slot, day = _ms(now), slot_at(now), now.astimezone(EASTERN).date().isoformat()
    provider = (client or schwab.get_client()).state()
    enabled = setting(ENABLE_NAME) != "0" and data_source.configured_mode() != data_source.WEBULL
    with reader(db_path) as connection:
        state = connection.execute("SELECT * FROM option_history_state WHERE id=1").fetchone()
        used, cap = used_bytes(connection), cap_bytes()
        bounds = session_bounds(now.astimezone(EASTERN).date())
        captured = {}
        if bounds:
            captured = {r[0]: (r[1], r[2]) for r in connection.execute(
                f"""SELECT underlying, COUNT(*), MAX(captured_ms) FROM option_history_snapshots WHERE dataset_id=?
                    AND underlying IN ({','.join('?' * len(UNDERLYINGS))}) AND slot_ms>=? AND slot_ms<? GROUP BY underlying""",
                (SCHWAB, *UNDERLYINGS, _ms(bounds[0]), _ms(bounds[1])))}
        tracked = dict(connection.execute("""SELECT underlying, COUNT(*) FROM option_history_contracts WHERE track_until_ms>?
                                             GROUP BY underlying""", (now_ms,)).fetchall())
        gaps = [dict(r) for r in connection.execute(
            "SELECT underlying, reason, attempts, last_ms FROM option_history_gaps WHERE session=? ORDER BY last_ms DESC", (day,))]
    due = min(session_slots(now.astimezone(EASTERN).date()), max(0, (now - bounds[0]) // SLOT + 1)) if bounds else 0
    last_success = state["last_success_ms"] if state else None
    free = _disk_free(db_path)
    if not enabled:
        health = "disabled"
    elif provider not in ("ok", "expiring"):
        health = "login_required" if provider != "unconfigured" else "unconfigured"
    elif used >= cap or free < MIN_FREE_BYTES:
        health = "disk_cap"
    elif slot is None:
        health = "market_closed"
    else:
        fresh = last_success is not None and now_ms - last_success <= 2 * SLOT_MS
        health = "ok" if fresh and (state["status"] == "ok") else "degraded" if fresh else "waiting" if due <= 1 else "stalled"
    return {
        "health": health, "enabled": enabled, "provider_state": provider, "market_open": slot is not None,
        "last_result": state["status"] if state else None, "last_attempt_at": iso(state["last_attempt_ms"]) if state else None,
        "last_success_at": iso(last_success), "next_capture_at": iso(_ms(_next_capture(now))) if enabled else None,
        "interval_minutes": 5, "min_dte": MIN_DTE, "max_dte": MAX_DTE,
        "disk": {"used_mb": round(used / 1024**2, 1), "cap_mb": cap // 1024**2, "estimated": True, "free_mb": free // 1024**2,
                 "new_contracts": used < cap * SELECTION_SHARE},
        "session": {"date": day if bounds else None, "slots_due": due, "symbols": [
            {"symbol": u, "captured": captured.get(u, (0, None))[0], "last_at": iso(captured.get(u, (0, None))[1]),
             "tracked_contracts": tracked.get(u, 0)} for u in UNDERLYINGS]},
        "gaps": [{"symbol": g["underlying"], "reason": g["reason"], "attempts": g["attempts"], "last_at": iso(g["last_ms"])} for g in gaps],
    }


def coverage(db_path, dataset_id: str, profile_id: str, start: date | None = None, end: date | None = None,
             *, now: datetime | None = None) -> dict:
    """Captured against expected five-minute slots, per underlying. A slot that is not there is reported, never hidden."""
    now = now or datetime.now(UTC)
    today = now.astimezone(EASTERN).date()
    end = min(end or today, today)
    with reader(db_path) as connection:
        found = dataset(connection, dataset_id, profile_id)
        if found is None:
            raise OptionHistoryError("Option dataset not found.", 404)
        symbols = list(UNDERLYINGS) if dataset_id == SCHWAB else _symbols(connection, dataset_id)
        if start is None:
            first = [r for u in symbols if (r := connection.execute(
                "SELECT MIN(slot_ms) FROM option_history_snapshots WHERE dataset_id=? AND underlying=?", (dataset_id, u)).fetchone()[0])]
            start = moment(min(first)).astimezone(EASTERN).date() if first else end
        start = max(start, end - timedelta(days=366))
        days = sessions_between(start, end)
        due = {d.isoformat(): min(session_slots(d), max(0, (now - session_bounds(d)[0]) // SLOT + 1)) for d in days}
        lo, hi = (_ms(session_bounds(days[0])[0]), _ms(session_bounds(days[-1])[1])) if days else (0, 0)
        rows, expected = [], sum(due.values())
        for symbol in symbols:
            by_day = {r["session"]: r for r in connection.execute(
                """SELECT session, COUNT(*) AS slots, MIN(captured_ms) AS first, MAX(captured_ms) AS last, SUM(quotes) AS quotes,
                          SUM(tracked) AS tracked, SUM(tracked_missing) AS missing, SUM(dropped) AS dropped
                   FROM option_history_snapshots WHERE dataset_id=? AND underlying=? AND slot_ms>=? AND slot_ms<? GROUP BY session""",
                (dataset_id, symbol, lo, hi))}
            slots = sum(r["slots"] for r in by_day.values())
            short = [{"date": d, "captured": by_day[d]["slots"] if d in by_day else 0, "expected": n}
                     for d, n in due.items() if n and (by_day[d]["slots"] if d in by_day else 0) < n]
            rows.append({
                "symbol": symbol, "expected_slots": expected, "captured_slots": slots,
                "coverage_pct": round(100 * slots / expected, 2) if expected else None,
                "first_at": iso(min((r["first"] for r in by_day.values()), default=None)),
                "last_at": iso(max((r["last"] for r in by_day.values()), default=None)),
                "quotes": sum(r["quotes"] for r in by_day.values()), "tracked_expected": sum(r["tracked"] for r in by_day.values()),
                "tracked_missing": sum(r["missing"] for r in by_day.values()), "dropped": sum(r["dropped"] for r in by_day.values()),
                "incomplete_sessions": len(short), "incomplete": short[-30:]})
        reasons = [dict(r) for r in connection.execute(
            """SELECT underlying AS symbol, reason, SUM(attempts) AS attempts, COUNT(*) AS sessions FROM option_history_gaps
               WHERE session>=? AND session<=? GROUP BY underlying, reason ORDER BY attempts DESC LIMIT 200""",
            (start.isoformat(), end.isoformat()))] if dataset_id == SCHWAB else []
    return {"dataset": {k: found[k] for k in ("id", "source", "name", "vendor")}, "start_date": start.isoformat(),
            "end_date": end.isoformat(), "sessions": len(days), "symbols": rows, "reasons": reasons}


def _symbols(connection, dataset_id) -> list[str]:
    """Distinct underlyings by hopping along the unique index, not by scanning every snapshot."""
    out, last = [], ""
    while row := connection.execute("""SELECT underlying FROM option_history_snapshots WHERE dataset_id=? AND underlying>?
                                       ORDER BY underlying LIMIT 1""", (dataset_id, last)).fetchone():
        last = row[0]
        out.append(last)
    return out


# ------------------------------------------------------------------------------------------- licensed CSV import

def _time(value: str, name: str) -> int:
    text = value.strip()
    if re.fullmatch(r"\d{13}", text):
        return int(text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{name} must be an ISO time with an offset, or epoch milliseconds.") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{name} needs a UTC offset, for example 2026-12-30T10:05:00-05:00.")
    return _ms(parsed)


def _number(row, name, *, low=None, high=None, whole=False, required=False):
    text = (row.get(name) or "").strip()
    if not text:
        if required:
            raise ValueError(f"{name} is missing.")
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{name} is not a number.") from None
    if (not math.isfinite(value) or (low is not None and value < low) or (high is not None and value > high)
            or (whole and value != int(value))):
        raise ValueError(f"{name} is out of range.")
    return int(value) if whole else value


def _parse_row(row, now_ms):
    """(snapshot, quote) of one CSV row, None for a row outside regular sessions, or ValueError."""
    kind = (row.get("quote_type") or "").strip().lower()
    if kind not in REAL_QUOTE_TYPES:
        raise ValueError("quote_type must be nbbo, bbo or quote. Modeled, theoretical and settlement prices are not quotes.")
    if (row.get("delayed") or "").strip().lower() not in ("", "0", "false", "no"):
        raise ValueError("Delayed quotes cannot be imported.")
    underlying = (row["underlying"] or "").strip().upper()
    info = schwab.parse_option(row["symbol"] or "")
    if info["underlying"] != underlying:
        raise ValueError("symbol does not belong to the underlying.")
    captured, spot_time, quoted = (_time(row[name] or "", name) for name in ("snapshot_time", "underlying_time", "quote_time"))
    if captured > now_ms:
        raise ValueError("snapshot_time is in the future.")
    if max(spot_time, quoted) > captured + FUTURE_SKEW_MS:
        raise ValueError("A quote is stamped after its own snapshot_time.")
    slot = slot_at(moment(captured))
    if slot is None or min(spot_time, quoted) < _ms(slot[1]):
        return None
    if info["expiry"] < moment(captured).astimezone(EASTERN).date().isoformat():
        raise ValueError("The contract had expired at snapshot_time.")
    spot_bid, spot_ask = (_number(row, name, low=0.0001, required=True) for name in ("underlying_bid", "underlying_ask"))
    if spot_ask < spot_bid:
        raise ValueError("The underlying quote is crossed.")
    snap = dict(underlying=underlying, slot_ms=_ms(slot[0]), captured_ms=captured, spot_bid=spot_bid, spot_ask=spot_ask,
                spot=_number(row, "underlying_last", low=0.0001) or (spot_bid + spot_ask) / 2, spot_time_ms=spot_time)
    quote = dict(symbol=info["symbol"], quote_time_ms=quoted, recv_ts_ms=captured, imp_vol=_number(row, "iv", low=0, high=20),
                 last=_number(row, "last", low=0), delta=_number(row, "delta", low=-1, high=1), gamma=_number(row, "gamma"),
                 theta=_number(row, "theta"), vega=_number(row, "vega"),
                 **{name: _number(row, name, low=0, required=True) for name in ("bid", "ask", "bid_size", "ask_size")},
                 **{name: _number(row, name, low=0, whole=True, required=True) for name in ("volume", "open_interest")})
    if quote["delta"] and (quote["delta"] > 0) != (info["kind"] == "CALL"):
        raise ValueError("delta has the wrong sign for this contract.")
    return snap, quote


def _parse_csv(text, now_ms):
    if len(text) > MAX_IMPORT_CHARS:
        raise OptionHistoryError(f"The file is larger than {MAX_IMPORT_CHARS // 1_000_000} MB. Split it and add the parts to one dataset.", 413)
    rows = csv.DictReader(io.StringIO(text.removeprefix("\ufeff")))
    header = [str(name or "").strip().lower() for name in rows.fieldnames or ()]
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        raise OptionHistoryError(f"The file has no column named {', '.join(missing)}.")
    unknown = [name[:40] for name in header if name not in (*REQUIRED, *OPTIONAL)]
    if unknown or len(set(header)) != len(header):
        raise OptionHistoryError(f"Remove unknown or repeated columns: {', '.join(unknown[:10]) or 'a repeated name'}.")
    rows.fieldnames = header
    snaps, first, errors, outside, thinned = {}, {}, [], 0, 0
    for number, row in enumerate(rows, start=2):
        if number > MAX_IMPORT_ROWS + 1:
            raise OptionHistoryError(f"The file has more than {MAX_IMPORT_ROWS:,} rows. Split it and add the parts to one dataset.", 413)
        if number % 2000 == 0:
            time.sleep(0.001)       # let the engine's threads run during a long parse
        try:
            if None in row or None in row.values():
                raise ValueError("The row has the wrong number of columns.")
            parsed = _parse_row(row, now_ms)
            if parsed is None:
                outside += 1
                continue
            snap, quote = parsed
            key = (snap["underlying"], snap["captured_ms"])
            held = snaps.setdefault(key, (snap, {}))
            if held[0] != snap:
                raise ValueError("The underlying quote differs between rows of one snapshot.")
            if quote["symbol"] in held[1]:
                raise ValueError("The contract appears twice in one snapshot.")
            held[1][quote["symbol"]] = quote
            slot = (snap["underlying"], snap["slot_ms"])
            first[slot] = min(first.get(slot, snap["captured_ms"]), snap["captured_ms"])
        except ValueError as error:
            errors.append({"row": number, "reason": str(error)[:200]})
            if len(errors) >= 25:
                break
    if errors:
        raise OptionHistoryError(f"Nothing was imported: {len(errors)}{'+' if len(errors) >= 25 else ''} invalid row(s).", rows=errors)
    # Like the recorder, keep the first snapshot of each five-minute slot.
    kept = []
    for (underlying, captured), (snap, quotes) in sorted(snaps.items(), key=lambda item: (item[0][1], item[0][0])):
        if first[underlying, snap["slot_ms"]] == captured:
            kept.append((snap, list(quotes.values())))
        else:
            thinned += 1
    if not kept:
        raise OptionHistoryError("The file has no quotes from a regular session.")
    return kept, outside, thinned


def import_csv(db_path, profile_id: str, text: str, *, name: str, vendor: str, license_ref: str, license_confirmed: bool,
               dataset_id: str | None = None, now: datetime | None = None) -> dict:
    """Validate a whole file first, then store it. Any invalid row refuses the file."""
    if license_confirmed is not True:
        raise OptionHistoryError("Confirm that your data licence allows this use.")
    if not _importing.acquire(blocking=False):
        raise OptionHistoryError("Another import is running. Wait for it to finish.", 409)
    try:
        return _import(db_path, profile_id, text, name, vendor, license_ref, dataset_id, now or datetime.now(UTC))
    finally:
        _importing.release()


def _batches(kept):
    """Parts of at most WRITE_ROWS quotes. One large snapshot is spread over several."""
    batch, room = [], WRITE_ROWS
    for snap, rows in kept:
        start = 0
        while start < len(rows):
            part = rows[start:start + room]
            batch.append((snap, part))
            start, room = start + len(part), room - len(part)
            if room <= 0:
                yield batch
                batch, room = [], WRITE_ROWS
    if batch:
        yield batch


def _import(db_path, profile_id, text, name, vendor, license_ref, dataset_id, now) -> dict:
    kept, outside, thinned = _parse_csv(text, _ms(now))
    count = sum(len(rows) for _, rows in kept)
    full = "The option history storage limit would be exceeded. Remove a dataset or raise the limit."
    with transaction(db_path) as connection:
        if not _import_room(connection, db_path, count):
            raise OptionHistoryError(full, 409)
        created = dataset_id is None
        if created:
            if connection.execute("SELECT COUNT(*) FROM option_history_datasets WHERE profile_id=?", (profile_id,)).fetchone()[0] >= MAX_IMPORT_DATASETS:
                raise OptionHistoryError(f"Keep at most {MAX_IMPORT_DATASETS} imported datasets.", 409)
            dataset_id = "oh_" + uuid4().hex
            connection.execute("INSERT INTO option_history_datasets VALUES (?, ?, 'import', ?, ?, ?, 0, ?)",
                               (dataset_id, profile_id, name, vendor, license_ref, stamp(now)))
        else:
            row = dataset(connection, dataset_id, profile_id)
            if row is None or row["source"] != "import":
                raise OptionHistoryError("Option dataset not found.", 404)
            if row["vendor"] != vendor:
                raise OptionHistoryError("This dataset came from another vendor. Start a new one.", 409)
    snapshots = added = duplicates = 0
    cache: dict = {}
    fresh, journal = set(), []          # what this file added, so that a failure can take exactly that back
    try:
        for batch in _batches(kept):        # short writes: the engine's own writes go in between
            entry = {"snapshots": [], "quotes": []}
            with transaction(db_path) as connection:
                # The recorder writes too, and the owner can delete the dataset meanwhile: judge both again under the lock.
                if dataset(connection, dataset_id, profile_id) is None:
                    raise OptionHistoryError("The dataset was deleted during the import.", 409)
                if not _import_room(connection, db_path, sum(len(rows) for _, rows in batch)):
                    raise OptionHistoryError(full, 409)
                for snap, rows in batch:
                    snapshot_id = _insert_snapshot(connection, dataset_id, snap)
                    if snapshot_id is not None:
                        snapshots += 1
                        fresh.add(snapshot_id)
                        entry["snapshots"].append(snapshot_id)
                    else:
                        # Another part of the same snapshot may be in another file; anything else in the slot is a repeat.
                        existing = connection.execute(
                            """SELECT id, captured_ms, spot_bid, spot_ask, spot_time_ms FROM option_history_snapshots
                               WHERE dataset_id=? AND underlying=? AND slot_ms=?""",
                            (dataset_id, snap["underlying"], snap["slot_ms"])).fetchone()
                        if tuple(existing)[1:] != tuple(snap[k] for k in ("captured_ms", "spot_bid", "spot_ask", "spot_time_ms")):
                            duplicates += len(rows)
                            continue
                        snapshot_id = existing[0]
                        if snapshot_id not in fresh:
                            ids = {_contract_id(connection, q["symbol"], cache) for q in rows}
                            held = {r[0] for r in connection.execute(
                                f"SELECT contract_id FROM option_history_quotes WHERE snapshot_id=? AND contract_id IN ({','.join('?' * len(ids))})",
                                (snapshot_id, *ids))}
                            entry["quotes"].append((snapshot_id, sorted(ids - held)))
                    new = _add_quotes(connection, dataset_id, snapshot_id, rows, cache)
                    added, duplicates = added + new, duplicates + len(rows) - new
            journal.append(entry)
            time.sleep(0.001)
    except BaseException:
        if created:
            delete_dataset(db_path, dataset_id, profile_id)
        else:
            _take_back(db_path, dataset_id, profile_id, journal)
        raise
    return {"dataset_id": dataset_id, "snapshots": snapshots, "quotes": added, "duplicates": duplicates,
            "outside_session": outside, "thinned_snapshots": thinned,
            "without_delta": sum(q["delta"] is None for _, rows in kept for q in rows),
            "first_at": iso(kept[0][0]["captured_ms"]), "last_at": iso(kept[-1][0]["captured_ms"])}


def _take_back(db_path, dataset_id, profile_id, journal):
    """Undo the stored part of a failed addition, newest first, in writes as short as those that stored it."""
    for entry in reversed(journal):
        with transaction(db_path) as connection:
            if dataset(connection, dataset_id, profile_id) is None:
                return                  # deleted meanwhile, and its ids may already belong to someone else
            for snapshot_id, ids in entry["quotes"]:
                gone = connection.executemany("DELETE FROM option_history_quotes WHERE snapshot_id=? AND contract_id=?",
                                              [(snapshot_id, contract) for contract in ids]).rowcount if ids else 0
                _count_quotes(connection, dataset_id, snapshot_id, -gone)
            _drop_snapshots(connection, dataset_id, entry["snapshots"])
        time.sleep(0.001)


def _drop_snapshots(connection, dataset_id, ids):
    if ids:
        chosen = f"dataset_id=? AND id IN ({','.join('?' * len(ids))})"
        held = connection.execute(f"SELECT COALESCE(SUM(quotes), 0) FROM option_history_snapshots WHERE {chosen}", (dataset_id, *ids)).fetchone()[0]
        connection.execute(f"DELETE FROM option_history_snapshots WHERE {chosen}", (dataset_id, *ids))
        connection.execute("UPDATE option_history_datasets SET quote_rows=quote_rows-? WHERE id=?", (held, dataset_id))


def delete_dataset(db_path, dataset_id: str, profile_id: str) -> bool:
    """Remove one import in writes of at most WRITE_ROWS quotes. The recorder's own dataset has no owner, so it can never match."""
    owned = "SELECT 1 FROM option_history_datasets WHERE id=? AND profile_id=?"
    while True:
        with transaction(db_path) as connection:
            if not connection.execute(owned, (dataset_id, profile_id)).fetchone():
                return False
            found = connection.execute("SELECT id, quotes FROM option_history_snapshots WHERE dataset_id=? LIMIT 200", (dataset_id,)).fetchall()
            if not found:
                connection.execute("DELETE FROM option_history_datasets WHERE id=?", (dataset_id,))
                return True
            batch, room = [], WRITE_ROWS
            for row in found:
                if row["quotes"] > room:
                    break
                batch.append(row["id"])
                room -= row["quotes"]
            if batch:
                _drop_snapshots(connection, dataset_id, batch)
            else:                       # one large snapshot: thin it out first
                gone = connection.execute(
                    """DELETE FROM option_history_quotes WHERE snapshot_id=? AND contract_id IN
                       (SELECT contract_id FROM option_history_quotes WHERE snapshot_id=? LIMIT ?)""", (found[0]["id"], found[0]["id"], WRITE_ROWS)).rowcount
                _count_quotes(connection, dataset_id, found[0]["id"], -gone)
        time.sleep(0.001)
