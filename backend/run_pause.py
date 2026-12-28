"""Pause, resume and the resume feasibility check for live paper automation runs (Prompt 79 E2).

Pause keeps a live run enabled (Stop still ends it) but marks it paused: the entry engine claims no candles for it, no
AI trade review or strategy selection call is made for it, and its pending unfilled automated entry orders are
cancelled. Risk management is untouched: the Tier-1 exit engine (``paper_automation.monitor_exits``) manages every
open automated position regardless of the run state, so hard stops, targets, trailing stops, time exits, the session
flatten and the mandatory 15:30-15:45 ET 0DTE flatten keep running while a run is paused. Strategy-signal exits (the
opposite edge of the strategy that opened a position) are candle decisions, so they wait for the resume.

Resume first runs ``feasibility``: deterministic Python over SQLite and the exchange calendar (no network, no model
call, never inside the candle loop). The outcome is ``feasible``, ``feasible_with_changes`` (with the list of changes,
e.g. a deterministic re-selection or waiting for the open) or ``not_feasible`` (with reasons; the desk offers "Start
fresh with these settings" instead). Resuming never replays missed candles: ``resumed_at`` bounds the claimable
candles, and every strategy state re-seeds from current completed bars on the first candle after the resume, so an
entry needs a fresh transition. Existing positions keep their own entry strategy's exit rules.

The same check runs when the entry engine starts after DOWNTIME_THRESHOLD since its last heartbeat:
a running run that fails it is paused by the system with the reason; a passing run continues with re-seeded states.
"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
import sqlite3
from uuid import uuid4

from .bar_reads import sessions as _sessions
from .paper import stamp, transaction
from .timeframes import EASTERN, INTERVAL_MINUTES, session_bounds

log = logging.getLogger(__name__)
_RECOVERY_BLOCKED = set()

def block_recovery_entries(db_path, run_id=None):
    _RECOVERY_BLOCKED.add((db_path.resolve(), run_id))


def recovery_blocks_entries(db_path, run_id):
    path = db_path.resolve()
    return (path, None) in _RECOVERY_BLOCKED or (path, run_id) in _RECOVERY_BLOCKED


_RECOVERY_STATE = {}


def note_recovery(db_path, failures, error):
    """The startup downtime check failed: shown in the run state until a retry passes."""
    since = _RECOVERY_STATE.get(db_path.resolve(), {}).get("since") or stamp(_now())
    _RECOVERY_STATE[db_path.resolve()] = {"status": "recovering", "failures": failures, "since": since,
                                          "error": type(error).__name__}


def clear_recovery(db_path):
    _RECOVERY_STATE.pop(db_path.resolve(), None)
    _RECOVERY_BLOCKED.discard((db_path.resolve(), None))


def recovery_state(db_path):
    return _RECOVERY_STATE.get(db_path.resolve())


def recovery_blocks_order(db_path, connection, order_id):
    if not _RECOVERY_BLOCKED:
        return False
    row = connection.execute("SELECT run_id FROM paper_automation_jobs WHERE order_id=?", (order_id,)).fetchone()
    return bool(row and recovery_blocks_entries(db_path, row["run_id"]))

DOWNTIME_THRESHOLD = timedelta(minutes=2)
# Maximum pause age, counted in regular-session opens that passed while paused. Past it the check recommends starting
# fresh: intraday state, the AI selection and the market regime no longer describe the run. Configurable with
# BULLWARD_MAX_PAUSED_SESSIONS: one number for every horizon, or "scalp=1,intraday=2,swing=5".
MAX_PAUSED_SESSIONS = {"scalp": 1, "intraday": 2, "swing": 5}
MAX_PAUSED_SESSIONS_ENV = "BULLWARD_MAX_PAUSED_SESSIONS"
MAX_SESSIONS_CEILING = 30
DATA_STALE = timedelta(minutes=5)           # newest bar or quote older than this while the market is open
COVERAGE_WINDOW = timedelta(hours=2)        # gap check window (bounded indexed read)
MIN_COVERAGE = 0.8
MIN_COVERAGE_MINUTES = 10
LATEST_LOOKBACK = timedelta(days=5)
EQUITY_CHANGE = 0.10
SCORECARD_MAX_AGE = timedelta(days=7)
OUTCOMES = ("feasible", "feasible_with_changes", "not_feasible")
LABELS = {"feasible": "Feasible", "feasible_with_changes": "Feasible with changes", "not_feasible": "Not feasible"}
EVENT_LIMIT = 20
_RANK = {name: index for index, name in enumerate(OUTCOMES)}


def _now(now=None):
    return (now or datetime.now(UTC)).astimezone(UTC)


def _parse(text):
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _reader(db_path):
    connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def _has(connection, table):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() \
        is not None


def duration(seconds):
    """Short human duration: '45 s', '12 min', '2 h 31 min', '3 d 4 h'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def max_paused_sessions(horizon):
    """Session opens a paused run may miss before the check recommends starting fresh."""
    limits = dict(MAX_PAUSED_SESSIONS)
    raw = os.environ.get(MAX_PAUSED_SESSIONS_ENV, "").strip()
    if raw:
        try:
            if "=" in raw:
                for part in raw.split(","):
                    key, value = part.split("=", 1)
                    if key.strip() in limits:
                        limits[key.strip()] = int(value)
            else:
                limits = {key: int(raw) for key in limits}
        except ValueError:
            limits = dict(MAX_PAUSED_SESSIONS)
    value = limits.get(horizon or "intraday", MAX_PAUSED_SESSIONS["intraday"])
    return min(max(int(value), 0), MAX_SESSIONS_CEILING)


# --------------------------------------------------------------------------- exchange calendar

def session_opens(since, now):
    """Regular-session opens in (since, now]: how many trading sessions began while the run was paused."""
    if now <= since:
        return 0
    if (now - since).days > 110:
        return MAX_SESSIONS_CEILING + 1
    return sum(1 for opened, _ in _sessions(since, now) if since < opened <= now)


def session_minutes(since, now):
    """Regular-session minutes in [since, now)."""
    if now <= since:
        return 0
    total = 0.0
    for opened, closed in _sessions(since, now):
        start, end = max(opened, since), min(closed, now)
        if end > start:
            total += (end - start).total_seconds() / 60
    return int(total)


def next_open(now, limit=15):
    day = now.astimezone(EASTERN).date()
    for _ in range(limit):
        bounds = session_bounds(day)
        if bounds and bounds[0] > now:
            return bounds[0]
        day += timedelta(days=1)
    return None


def previous_sessions(moment, count=1, limit=20):
    """The last ``count`` regular sessions (open, close) that opened before ``moment``'s ET day, newest first."""
    day, out = moment.astimezone(EASTERN).date(), []
    for _ in range(limit):
        day -= timedelta(days=1)
        if bounds := session_bounds(day):
            out.append(bounds)
            if len(out) == count:
                break
    return out


def _et(moment, fmt="%a %b %d %H:%M"):
    return moment.astimezone(EASTERN).strftime(fmt) + " ET"


def market(now):
    """The regular session at ``now``: open, pre_open, after_close, weekend or holiday, with early close and next open."""
    local = now.astimezone(EASTERN)
    bounds = session_bounds(local.date())
    early = bool(bounds and bounds[1].astimezone(EASTERN).time() < time(16))
    if bounds is None:
        state = "weekend" if local.weekday() >= 5 else "holiday"
    elif now < bounds[0]:
        state = "pre_open"
    elif now >= bounds[1]:
        state = "after_close"
    else:
        state = "open"
    upcoming = next_open(now) if state != "open" else None
    return {"state": state, "open": state == "open", "early_close": early,
            "close": bounds[1].isoformat() if bounds else None,
            "next_open": upcoming.isoformat() if upcoming else None,
            "label": {"open": "Market open", "pre_open": "Before the open", "after_close": "After the close",
                      "weekend": "Weekend: market closed", "holiday": "Exchange holiday: market closed"}[state]
            + (f" (early close {_et(bounds[1], '%H:%M')})" if early else "")}


# --------------------------------------------------------------------------- heartbeat

def beat(db_path, now=None):
    """Checkpoint the engine wall clock and each active run's portfolio context."""
    now = stamp(_now(now))
    with _reader(db_path) as connection:
        if not _has(connection, "engine_heartbeat"):
            return
        snapshots = []
        for r in connection.execute(
                "SELECT * FROM paper_automation_runs WHERE enabled=1 AND paused_at IS NULL AND replay_start IS NULL"):
            context, earlier = _context(connection, r), _recovery_context(connection, r["id"], _parse(now))
            if earlier and "webull" in earlier:
                # The destination this run was started with. A heartbeat must not approve a changed paper link.
                context["webull"] = earlier["webull"]
            snapshots.append((r["id"], now, json.dumps(context)))
    with transaction(db_path) as connection:
        connection.execute("INSERT INTO engine_heartbeat VALUES ('entry', ?) ON CONFLICT(name) DO UPDATE SET "
                           "at=excluded.at", (now,))
        connection.executemany(
            """INSERT INTO automation_recovery_context VALUES (?, ?, ?) ON CONFLICT(run)
               DO UPDATE SET at=excluded.at, context_json=excluded.context_json""", snapshots)


def last_beat(db_path):
    with _reader(db_path) as reader:
        if not _has(reader, "engine_heartbeat"):
            return None
        row = reader.execute("SELECT at FROM engine_heartbeat WHERE name='entry'").fetchone()
    return _parse(row[0]) if row else None


# --------------------------------------------------------------------------- run facts

def _symbols(connection, run):
    rows = [r[0] for r in connection.execute("SELECT ticker FROM run_symbols WHERE run=? ORDER BY rowid",
                                             (run["id"],))] if _has(connection, "run_symbols") else []
    return rows or [run["symbol"]]


def _equity(connection, book):
    from . import paper_automation as pa, venues
    link = venues.linked(connection, book)
    if link:
        try:
            value = json.loads(link["snapshot"]).get("value")
        except (TypeError, ValueError):
            value = None
        return None if value is None else str(value)
    found = pa.portfolio_equity(connection, book)
    return found["equity"] if found else None


def _link(connection, book):
    """Webull paper link identity as a short one-way digest (never the account identity itself)."""
    from . import venues
    link = venues.linked(connection, book)
    if not link:
        return None
    return hashlib.sha256(str(link["fingerprint"]).encode()).hexdigest()[:12]


def _positions(connection, run_id):
    if not _has(connection, "automation_positions"):
        return []
    return [dict(row) for row in connection.execute(
        "SELECT * FROM automation_positions WHERE run=? AND status IN ('pending','open','exiting','error') "
        "ORDER BY created_at", (run_id,))]


def _context(connection, run):
    """What the resume check compares against: positions, equity, risk level and destination at pause time."""
    from .risk import risk_level
    level = risk_level(connection, run["book"]) if _has(connection, "paper_risk") else "balanced"
    return {"positions": [{"id": p["id"], "symbol": p["symbol"], "code": p["code"], "instrument": p["instrument"],
                           "quantity": p["quantity"], "status": p["status"]} for p in _positions(connection, run["id"])],
            "equity": _equity(connection, run["book"]), "risk_level": level, "webull": _link(connection, run["book"])}


def _contracts(connection, book):
    from . import venues
    link = venues.linked(connection, book)
    if link:
        holdings = json.loads(link["snapshot"]).get("position_details", [])
        return {p["symbol"] for p in holdings if p.get("instrument") == "OPTION" and p.get("shares")}
    if not venues.exists(connection, "contracts"):
        return set()
    return {r[0] for r in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,))}


def _pause_context(connection, run_id):
    if not _has(connection, "automation_run_events"):
        return None
    row = connection.execute("SELECT context_json FROM automation_run_events WHERE run=? AND kind IN "
                             "('pause','auto_pause') ORDER BY at DESC, rowid DESC LIMIT 1", (run_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def _recovery_context(connection, run_id, at):
    """The run's last recorded portfolio context at or before ``at``."""
    row = connection.execute("SELECT context_json FROM automation_recovery_context WHERE run=? AND at<=?",
                             (run_id, stamp(at))).fetchone()
    return json.loads(row[0]) if row else None


def _latest_data(reader, symbol, now):
    """Separate the latest completed bar from market quotes. A fresh bar does not validate a quote."""
    from .observations import SOURCE
    lower = int((now - LATEST_LOOKBACK).timestamp() * 1000)
    upper = int(now.timestamp() * 1000)
    latest_bar = None
    row = reader.execute("SELECT MAX(source_time_ms) FROM observations WHERE ticker=? AND source_time_ms>=? "
                         "AND source_time_ms<=? AND source=?", (symbol, lower, upper, SOURCE)).fetchone()
    if row and row[0]:
        latest_bar = datetime.fromtimestamp(row[0] / 1000, UTC)
    if _has(reader, "webull_bars"):
        bar = reader.execute("SELECT MAX(minute) FROM webull_bars WHERE symbol=? AND minute>=? AND minute<=?",
                             (symbol, (now - LATEST_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))).fetchone()
        moment = _parse(bar[0]) if bar and bar[0] else None
        if moment is not None:
            moment += timedelta(minutes=1)
            latest_bar = max(latest_bar, moment) if latest_bar else moment
    return latest_bar


def _coverage(reader, symbol, since, now):
    """(bars, expected) regular-session minutes since the pause, within COVERAGE_WINDOW (bounded indexed read)."""
    from .automation_engine import _completed_minutes
    lower = max(since, now - COVERAGE_WINDOW)
    expected = session_minutes(lower, now)
    if expected <= 0:
        return 0, 0
    bars = _completed_minutes(reader, symbol, lower, now)
    return len(bars), expected


# --------------------------------------------------------------------------- feasibility

def _check(key, label, status, detail):
    return {"key": key, "label": label, "status": status, "detail": detail}


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def feasibility(db_path, run_id, *, now=None, since=None):
    """Deterministic resume check of a paused run (or, with ``since``, of a running run after backend downtime).

    Checks elapsed time against the interval and horizon (max pause age in session opens), the market session now,
    0DTE and expired option contracts and the flatten cutoff, the age of the strategy selection and scorecards
    against the re-check window, whether the open positions still exist, quote/data freshness and gaps, and risk and
    portfolio changes (equity, risk level, Webull paper link). Read-only; no network and no model call."""
    from . import option_chain, paper_automation as pa, risk as risk_rules, strategy_selection, venues
    now = _now(now)
    with _reader(db_path) as reader:
        run = pa._run(reader, run_id)
        if not run["enabled"]:
            raise ValueError("The run is stopped.")
        if run["replay_start"] is not None:
            raise ValueError("Replay runs are stepped from the replay panel.")
        cfg = pa._settings(reader, run_id) or {}
        symbols = _symbols(reader, run)
        base = max(since, _parse(pa.run_floor(run))) if since else _parse(run["paused_at"] if pa.paused(run) else None)
        if base is None:
            raise ValueError("The run is not paused.")
        context = _pause_context(reader, run_id) if since is None else _recovery_context(reader, run_id, now)
        positions = _positions(reader, run_id)
        contracts = _contracts(reader, run["book"])
        contracts.update(p["code"] for p in positions if p["instrument"] == "option"
                         and p["status"] in ("open", "exiting", "error"))
        held = {p["id"]: pa._held(reader, p) for p in positions}
        link = venues.linked(reader, run["book"])
        remote = json.loads(link["snapshot"]) if link else {}
        synced = _parse(remote.get("synced"))
        if synced and abs(now - synced) <= DATA_STALE:
            quantities = {p["symbol"]: p["shares"] for p in remote.get("position_details", [])}
            held.update({p["id"]: quantities.get(p["code"], 0) for p in positions if p["venue"] == "webull"})
        current_ctx = _context(reader, run)
        earlier = {p["id"]: dict(p) for p in (context or {}).get("positions", [])}
        gone = []
        for item in earlier.values():
            if item["id"] in held:
                continue
            row = reader.execute("SELECT status, exit_reason, closed_at, note FROM automation_positions WHERE id=?",
                                 (item["id"],)).fetchone()
            gone.append(dict(item, now=dict(row) if row else None))
        data = {}
        for symbol in symbols:
            latest = _latest_data(reader, symbol, now)
            bars, expected = _coverage(reader, symbol, base, now)
            quote_gate, _ = pa._stock_quote_gate(reader, symbol, now, interval=run["interval"])
            data[symbol] = {"latest": latest, "bars": bars, "expected": expected, "quote_gate": quote_gate}
        pending_webull = _pending_webull(reader, run_id)
    horizon = strategy_selection.horizon_for(cfg.get("horizon"), run["interval"])
    elapsed = (now - base).total_seconds()
    checks, changes, reasons, reselect = [], [], [], []

    # 1. Elapsed time against the interval and horizon (max pause age).
    opens = session_opens(base, now)
    limit = max_paused_sessions(horizon)
    minutes = session_minutes(base, now)
    missed = minutes // INTERVAL_MINUTES.get(run["interval"], 1)
    sessions_text = f"{opens} market open{'s' if opens != 1 else ''}"
    if opens > limit:
        text = (f"Paused {duration(elapsed)} across {sessions_text}; a {horizon} run allows at most {limit}. Its "
                "intraday state, strategy selection and market regime are out of date: start fresh.")
        checks.append(_check("elapsed", "Time elapsed", "block", text))
        reasons.append(text)
    else:
        detail = (f"Paused {duration(elapsed)} ({sessions_text}; limit {limit} for a {horizon} run). "
                  + (f"{missed} {run['interval']} candle{'s' if missed != 1 else ''} closed meanwhile; they are not "
                     "replayed." if missed else "No candle closed meanwhile.")
                  + " Strategy states re-seed from current completed bars, so entries wait for a fresh transition.")
        checks.append(_check("elapsed", "Time elapsed", "ok", detail))

    # 2. Market session now.
    session = market(now)
    if session["open"]:
        window = pa.entry_deadline(cfg, now) if cfg else None
        if window and now >= window[0]:
            text = (f"{session['label']}, but this exit profile takes no new entries after {_et(window[0], '%H:%M')} "
                    "today; exits continue and entries resume next session.")
            checks.append(_check("session", "Market session", "change", text))
            changes.append(text)
        else:
            checks.append(_check("session", "Market session", "ok",
                                 f"{session['label']} until {_et(datetime.fromisoformat(session['close']), '%H:%M')}."))
    else:
        opening = _parse(session["next_open"])
        text = f"{session['label']}. The run resumes at the next open" + (f", {_et(opening)}." if opening else ".")
        checks.append(_check("session", "Market session", "change", text))
        changes.append(text)

    # 3. Option contracts: expired, 0DTE and the flatten cutoff.
    today = risk_rules.to_eastern(now).date()
    option_notes, option_block = [], []
    for code in sorted(contracts):
        try:
            expiry = option_chain.contract(code)["expiry"]
            expiry_day = risk_rules._expiry_date(expiry)
        except Exception:
            option_block.append(f"{code}: the contract expiry cannot be read. Reconcile it first.")
            continue
        if expiry_day < today:
            option_block.append(f"{code} expired on {expiry_day.isoformat()} and is still recorded as "
                                "open. Reconcile it before trading this portfolio again.")
        elif expiry_day == today:
            cutoff = risk_rules.flatten_time(expiry)
            if now >= cutoff.astimezone(UTC):
                option_block.append(f"{code} expires today and is past the {cutoff.strftime('%H:%M')} ET "
                                    "flatten cutoff while still open. Close it manually.")
            else:
                managed = any(p["code"] == code and p["status"] != "pending" for p in positions)
                option_notes.append(f"{code} expires today: the mandatory flatten from {cutoff.strftime('%H:%M')} ET "
                                    + ("still applies." if managed else "applies to managed positions. Review this holding."))
    if option_block:
        checks.append(_check("options", "Option contracts", "block", " ".join(option_block)))
        reasons.extend(option_block)
    elif option_notes:
        checks.append(_check("options", "Option contracts", "change", " ".join(option_notes)))
        changes.extend(option_notes)
    else:
        checks.append(_check("options", "Option contracts", "ok",
                             "No 0DTE or expired contracts in this portfolio."))

    # 4. Strategy selection and scorecard age against the re-check window.
    selections = []
    if cfg.get("selection") == "auto":
        window = timedelta(minutes=strategy_selection.recheck_minutes())
        stale, old_cards, watch = [], [], []
        for symbol in symbols:
            state = strategy_selection.current(db_path, run_id, symbol) or {}
            chosen = _parse(state.get("chosen_at"))
            age = (now - chosen).total_seconds() if chosen else None
            needs = chosen is None or now - chosen >= window
            active = [m.get("label") or m.get("strategy") for m in state.get("active") or []]
            names = {m.get("strategy") for m in state.get("active") or []}
            generated = [_parse((c.get("scorecard") or {}).get("generated_at")) for c in state.get("candidates") or []
                         if c.get("strategy") in names]
            generated = [g for g in generated if g is not None]
            card_age = (now - min(generated)).total_seconds() if generated else None
            old = card_age is not None and card_age >= SCORECARD_MAX_AGE.total_seconds()
            if needs or old:
                stale.append(symbol)
            if old:
                old_cards.append(f"{symbol} ({duration(card_age)})")
            if state.get("status") == "awaiting_confirmation":
                watch.append(symbol)
            selections.append({"symbol": symbol, "active": active, "status": state.get("status"),
                               "source": state.get("source"), "chosen_at": state.get("chosen_at"),
                               "age_seconds": None if age is None else int(age), "stale": needs,
                               "scorecard_age_seconds": None if card_age is None else int(card_age)})
        reselect = stale
        notes = []
        if stale:
            notes.append(f"Selection or scorecards for {', '.join(stale)} need review (selection re-check every "
                         f"{int(window.total_seconds() // 60)} min): a deterministic re-selection runs at resume and the AI re-check is queued "
                         "(the run never waits for it).")
        if old_cards:
            notes.append(f"Scorecards older than {SCORECARD_MAX_AGE.days} days: {', '.join(old_cards)}. Refresh "
                         "recommendations (cached history) to update them.")
        if notes:
            checks.append(_check("selection", "Strategy selection", "change", " ".join(notes)))
            changes.extend(notes)
        else:
            checks.append(_check("selection", "Strategy selection", "ok",
                                 "Selections are within the re-check window."))
        if watch:
            checks.append(_check("watch_only", "Watch-only tickers", "ok",
                                 f"{', '.join(watch)} stay watch-only until a proposal is confirmed."))
    else:
        checks.append(_check("selection", "Strategy selection", "ok",
                             f"Fixed strategy ({cfg.get('strategy') or run['strategy']}); nothing to re-select."))

    # 5. Positions: still there, closed meanwhile, or changed outside automation.
    notes = []
    if link and (not synced or abs(now - synced) > DATA_STALE):
        notes.append("The Webull paper snapshot is stale. The venue must refresh before entries can route.")
    for item in gone:
        found = item.get("now") or {}
        how = found.get("exit_reason") or found.get("status") or "closed"
        notes.append(f"{item['symbol']} {item['instrument']} position ({item['quantity']}) was closed while paused "
                     f"({str(how).replace('_', ' ')}).")
    for position in positions:
        quantity = held.get(position["id"])
        if quantity is not None and quantity < position["quantity"] and position["status"] != "pending":
            notes.append(f"{position['symbol']}: {quantity} of {position['quantity']} remain in the account (changed "
                         "outside automation); the exit engine manages the remainder.")
        if position["status"] == "error":
            notes.append(f"{position['symbol']}: an exit failed earlier; the exit engine keeps retrying it. Check the "
                         "order history.")
        if position["status"] == "pending" and position["venue"] != "local":
            notes.append(f"{position['symbol']}: an entry ticket at Webull is still pending. It is managed if it "
                         "fills; cancel it at Webull if unwanted.")
    if pending_webull:
        text = "Webull paper has unresolved automated entries. Resume after the broker confirms their status."
        checks.append(_check("positions", "Open positions", "block", " ".join([text, *notes])))
        reasons.append(text)
    elif notes:
        checks.append(_check("positions", "Open positions", "change", " ".join(notes)))
        changes.extend(notes)
    else:
        count = len(positions)
        checks.append(_check("positions", "Open positions", "ok",
                             f"{count} managed position{'s' if count != 1 else ''} unchanged; each keeps its entry "
                             "strategy's exit rules." if count else "No open automated positions."))

    # 6. Quote and data freshness, and gaps since the pause.
    notes = []
    for symbol in symbols:
        info = data[symbol]
        latest = info["latest"]
        if session["open"]:
            if latest is None:
                notes.append(f"{symbol}: no recent data; entries wait for fresh quotes.")
            elif now - latest > DATA_STALE:
                notes.append(f"{symbol}: newest data is {duration((now - latest).total_seconds())} old; entries wait "
                             "for fresh quotes (the quote gate blocks stale quotes).")
            if not info["quote_gate"]["ok"]:
                reason = info["quote_gate"]["reasons"][0]["message"]
                notes.append(f"{symbol}: Level 1 quote gate · {reason}")
        if info["expected"] >= MIN_COVERAGE_MINUTES and info["bars"] < MIN_COVERAGE * info["expected"]:
            notes.append(f"{symbol}: {info['bars']} of {info['expected']} regular-session minutes since the pause "
                         "have bars (gaps); states re-seed from the bars available.")
    if notes:
        checks.append(_check("data", "Quotes and data", "change", " ".join(notes)))
        changes.extend(notes)
    else:
        newest = [d["latest"] for d in data.values() if d["latest"]]
        checks.append(_check("data", "Quotes and data", "ok",
                             ("Fresh data" if session["open"] else "Market closed; data resumes at the open")
                             + (f" (newest {_et(max(newest), '%H:%M')})." if newest else ".")))

    # 7. Risk and portfolio changes since the pause.
    notes, blocks = [], []
    if refusal := pa._overnight_refusal(cfg):
        blocks.append(refusal)
    if context:
        if context.get("webull") != current_ctx["webull"]:
            blocks.append("The Webull paper link changed since the pause. Start fresh to confirm the destination.")
        if context.get("risk_level") != current_ctx["risk_level"]:
            notes.append(f"Risk level changed from {context.get('risk_level')} to {current_ctx['risk_level']}; new "
                         "entries size at the new level.")
        before, after = _decimal(context.get("equity")), _decimal(current_ctx["equity"])
        if before and after is not None and before > 0:
            change = (after - before) / before
            if abs(change) >= Decimal(str(EQUITY_CHANGE)):
                notes.append(f"Equity changed {float(change) * 100:+.1f}% since the pause (${float(before):,.2f} to "
                             f"${float(after):,.2f}); sizing uses current equity.")
    if blocks:
        checks.append(_check("risk", "Risk and portfolio", "block", " ".join(blocks)))
        reasons.extend(blocks)
    elif notes:
        checks.append(_check("risk", "Risk and portfolio", "change", " ".join(notes)))
        changes.extend(notes)
    else:
        checks.append(_check("risk", "Risk and portfolio", "ok",
                             f"Risk level {current_ctx['risk_level']}; " + (
                                 "no equity, risk or destination change since the pause." if context else
                                 "current equity sizes new entries.")))

    outcome = "not_feasible" if reasons else "feasible_with_changes" if changes else "feasible"
    return {"run": run_id, "outcome": outcome, "label": LABELS[outcome], "checked_at": now.isoformat(),
            "since": base.isoformat(), "elapsed_seconds": int(elapsed), "elapsed": duration(elapsed),
            "purpose": "downtime" if since is not None else "resume", "market": session, "horizon": horizon,
            "interval": run["interval"], "sessions_opened": opens, "max_paused_sessions": limit,
            "candles_missed": missed, "checks": checks, "changes": changes, "reasons": reasons,
            "reselect": reselect, "selections": selections}


# --------------------------------------------------------------------------- pause / resume

def _event(connection, run_id, kind, at, actor, *, elapsed=None, reason=None, context=None, result=None):
    connection.execute(
        "INSERT INTO automation_run_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uuid4().hex, run_id, kind, stamp(at), actor, None if elapsed is None else int(elapsed),
         (reason or "")[:500] or None, json.dumps(context) if context is not None else None,
         json.dumps(_compact(result)) if result is not None else None))


def _compact(result):
    keys = ("outcome", "label", "checked_at", "since", "elapsed_seconds", "elapsed", "purpose", "checks", "changes",
            "reasons", "sessions_opened", "max_paused_sessions", "candles_missed")
    return {key: result.get(key) for key in keys}


def _cancel_entries(connection, run_id, reason):
    """Cancel this run's pending unfilled automated entry orders (local paper BUY orders) and close out in-flight
    candles. Pending exit orders stay: they belong to risk management. Returns the number of cancelled orders."""
    cancelled = connection.execute(
        """UPDATE paper_orders SET status = 'rejected', reason = ? WHERE status = 'pending' AND side = 'buy' AND id IN
           (SELECT order_id FROM paper_automation_jobs WHERE run_id = ? AND status = 'pending'
            AND order_id IS NOT NULL) RETURNING id""",
        (reason, run_id)).fetchall()
    ids = [row[0] for row in cancelled]
    if ids:
        connection.executemany("UPDATE paper_automation_jobs SET status = 'skipped', reason = ? WHERE order_id = ? "
                               "AND run_id = ? AND status = 'pending'", [(reason, order, run_id) for order in ids])
    connection.execute(
        """UPDATE paper_automation_jobs SET status = 'skipped', reason = ?
           WHERE run_id = ? AND status IN ('preparing', 'awaiting_capture', 'analyzing')""",
        ("Paused before this candle finished. No order.", run_id))
    return len(ids)


def _pending_webull(connection, run_id):
    from . import venues
    if not venues.exists(connection, "tickets"):
        return []
    return [row[0] for row in connection.execute(
        """SELECT t.id FROM tickets t JOIN paper_automation_jobs j ON j.id=t.job
           WHERE t.book=(SELECT book FROM paper_automation_runs WHERE id=?) AND j.run_id=?
             AND t.side='BUY' AND t.job IS NOT NULL
             AND t.status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""", (run_id, run_id))]


def pause(db_path, run_id, *, actor="owner", reason=None, now=None, at=None, result=None, kind="pause"):
    """Pause a running live run. Idempotent for an already paused run. Returns the automation state."""
    from . import paper_automation as pa, strategy_selection, venues
    now = _now(now)
    at = _now(at) if at else now
    with _reader(db_path) as reader:
        book = pa._run(reader, run_id)["book"]
    with venues.entry_dispatch_lock(db_path, book), transaction(db_path) as connection:
        run = pa._run(connection, run_id)
        if not run["enabled"]:
            raise ValueError("The run is stopped.")
        if run["replay_start"] is not None:
            raise ValueError("Replay runs are stepped from the replay panel; stop them instead.")
        if not pa.paused(run):
            context = _recovery_context(connection, run_id, at) if kind == "auto_pause" else None
            context = context or _context(connection, run)
            note = "Automation paused before the fill. Entries resume only after the owner resumes the run." \
                if actor == "owner" else "Automation paused after backend downtime before the fill."
            context["cancelled_entries"] = _cancel_entries(connection, run_id, note)
            connection.execute("UPDATE paper_automation_runs SET paused_at=?, paused_by=?, pause_reason=? WHERE id=?",
                               (stamp(at), actor, (reason or "")[:500] or None, run_id))
            _event(connection, run_id, kind, now, actor, elapsed=(now - at).total_seconds() if kind == "auto_pause"
                   else None, reason=reason, context=context, result=result)
    strategy_selection.SUPERVISOR.drop(run_id, cancel=True)
    strategy_selection.forget(run_id)
    return pa.automation_state(db_path, run_id)


def _reselect(db_path, run_id, cfg, symbols, now):
    """Deterministic re-selection results for ``symbols`` (bounded scorecard reads, before any write lock)."""
    from . import paper_automation as pa, strategy_selection
    auto_horizon = cfg.get("horizon_mode") == "auto"
    allow_overnight = pa.overnight_permitted(cfg) if auto_horizon else bool(cfg.get("allow_overnight", False))
    automation_mode = cfg.get("automation_mode", "legacy")
    allowed = strategy_selection.allowed_horizons(allow_overnight=allow_overnight, automation_mode=automation_mode) if auto_horizon else ()
    out = []
    for symbol in symbols:
        current = strategy_selection.current(db_path, run_id, symbol)
        horizon_summary = None
        if auto_horizon:
            horizon, interval, horizon_summary = strategy_selection.resolve_multi_horizon(
                db_path, symbol, allow_overnight=allow_overnight, fallback_interval=cfg["interval"],
                automation_mode=automation_mode,
            )
            candidates = strategy_selection.build_candidates(db_path, symbol, horizon, interval)
            if (not any(c["eligible"] for c in candidates)
                    and current
                    and current.get("horizon") in allowed
                    and current.get("interval")
                    and (current.get("horizon") != horizon or current.get("interval") != interval)):
                cur_candidates = strategy_selection.build_candidates(
                    db_path, symbol, current["horizon"], current["interval"]
                )
                if (any(c["eligible"] for c in cur_candidates)
                        or (current.get("source") == "owner" and current.get("status") == "active")
                        or (current.get("status") == "active" and not strategy_selection.is_expired(current, now))):
                    horizon, interval, candidates = current["horizon"], current["interval"], cur_candidates
        else:
            horizon = strategy_selection.horizon_for(cfg.get("horizon"), cfg["interval"])
            interval = cfg["interval"]
            candidates = strategy_selection.build_candidates(db_path, symbol, horizon, interval)
        result = strategy_selection.deterministic(
            candidates, symbol=symbol, horizon=horizon, interval=interval, now=now, current=current,
            reason="Resume: deterministic re-selection; the AI re-check runs in the background.")
        if horizon_summary:
            result["horizon_summary"] = horizon_summary
        out.append((result, current))
    return out


def _reseed(connection, run_id, symbols):
    """Flag every symbol's stored strategy state so the next candle only re-seeds it (no edge from a stale state)."""
    for symbol in symbols:
        updated = connection.execute(
            "UPDATE automation_signals SET signal_json = json_set(signal_json, '$.reseed', json('true')) "
            "WHERE run = ? AND symbol = ?", (run_id, symbol)).rowcount
        if not updated:
            connection.execute("INSERT INTO automation_signals VALUES (?, ?, '', 0, ?)",
                               (run_id, symbol, json.dumps({"strategy": None, "signal": 0, "reseed": True})))


RESEED_GRACE = timedelta(minutes=10)


def _reseed_stale(connection, run_id, symbols, interval, opened):
    """Pre-open: re-seed only the states that miss the end of the previous session. A state recorded on its last
    candle is current, so the first candle of the new session can still signal a transition. A 1d state is recorded
    after the next open, so its previous one is two sessions back."""
    sessions = previous_sessions(opened, 2)
    stale = []
    for symbol in symbols:
        row = connection.execute("SELECT candle, signal_json FROM automation_signals WHERE run=? AND symbol=?",
                                 (run_id, symbol)).fetchone()
        candle = _parse(row["candle"]) if row and row["candle"] else None
        used = (json.loads(row["signal_json"]).get("interval") if row else None) or interval
        minutes = INTERVAL_MINUTES.get(used, 1)
        if used == "1d":
            oldest = sessions[1][0] if len(sessions) > 1 else None
        else:
            oldest = sessions[0][1] - max(timedelta(minutes=2 * minutes), RESEED_GRACE) if sessions else None
        if candle is None or oldest is None or candle < oldest:
            stale.append(symbol)
    _reseed(connection, run_id, stale)


def _apply(db_path, run_id, result, *, now, actor, kind, require_paused):
    """Resume (or downtime-continue) under one short write transaction after the outside-lock re-selection."""
    from . import paper_automation as pa, strategy_selection
    with _reader(db_path) as reader:
        run = pa._run(reader, run_id)
        cfg = dict(pa._settings(reader, run_id) or {}, interval=run["interval"])
        symbols = _symbols(reader, run)
    reselected = _reselect(db_path, run_id, cfg, result.get("reselect") or [], now) \
        if cfg.get("selection") == "auto" else []
    stored = []
    with transaction(db_path) as connection:
        run = pa._run(connection, run_id)
        if not run["enabled"]:
            raise ValueError("The run was stopped.")
        if require_paused and not pa.paused(run):
            raise ValueError("The run is not paused.")
        if require_paused and _parse(run["paused_at"]) != _parse(result["since"]):
            raise ValueError("The pause changed. Review the latest feasibility check.")
        if not require_paused and pa.paused(run):
            return None
        if _pending_webull(connection, run_id):
            raise ValueError("Webull paper still has unresolved automated entries.")
        if kind == "continue":
            _cancel_entries(connection, run_id, "Backend restarted before the entry filled.")
        connection.execute("UPDATE paper_automation_runs SET paused_at=NULL, paused_by=NULL, pause_reason=NULL, "
                           "resumed_at=? WHERE id=?", (stamp(now), run_id))
        _reseed(connection, run_id, symbols)
        for selection, current in reselected:
            stored.append(strategy_selection.insert(connection, run_id, selection, trigger="resume",
                                                    previous=current))
        reason = None if not result.get("changes") else "; ".join(result["changes"])[:500]
        _event(connection, run_id, kind, now, actor, elapsed=result.get("elapsed_seconds"), reason=reason,
               result=result)
    strategy_selection.forget(run_id)
    for state in stored:
        strategy_selection.remember(run_id, state["symbol"], state)
    # The supervisor re-reads each ticker; a re-selected one has no AI check yet, so its AI re-check is due at once.
    strategy_selection.SUPERVISOR.drop(run_id)
    _RECOVERY_BLOCKED.discard((db_path.resolve(), run_id))
    from . import daily_history_sync
    daily_history_sync.wake()
    return stored


def resume(db_path, run_id, *, expected=None, actor="owner", now=None):
    """Owner resume after reviewing the check. ``expected`` is the outcome the owner saw: a worse current outcome
    raises so the owner reviews it again. A not_feasible run cannot resume (start fresh instead)."""
    from . import paper_automation as pa
    now = _now(now)
    result = feasibility(db_path, run_id, now=now)
    if result["outcome"] == "not_feasible":
        raise ValueError("Resume is not feasible: " + " ".join(result["reasons"]) + " Start fresh with these "
                         "settings instead.")
    if expected in _RANK and _RANK[result["outcome"]] > _RANK[expected]:
        raise ValueError(f"The feasibility check changed since you reviewed it ({result['label']}). Review it again.")
    _apply(db_path, run_id, result, now=now, actor=actor, kind="resume", require_paused=True)
    return pa.automation_state(db_path, run_id)


def start_fresh(db_path, run_id, *, webull_paper):
    """Replace a paused run using its stored configuration and the normal start validations."""
    from . import paper_automation as pa, venues

    with _reader(db_path) as reader:
        run = pa._run(reader, run_id)
        if not run["enabled"] or not pa.paused(run):
            raise ValueError("The run is not paused.")
        saved = pa._settings(reader, run_id) or {}
        symbols = _symbols(reader, run)
        mode = pa._job_mode(reader, run, symbols[0])
        options = venues.exists(reader, "option_runs") and reader.execute(
            "SELECT 1 FROM option_runs WHERE run=?", (run_id,)).fetchone() is not None
        mixed = venues.exists(reader, "mixed_runs") and reader.execute(
            "SELECT 1 FROM mixed_runs WHERE run=?", (run_id,)).fetchone() is not None
        # Auto-selection uses fresh scorecards. Failed proposals need a new confirmation.
        auto = saved.get("selection") == pa.AUTO
        settings = pa.AutomationStart(
            book=run["book"], symbol=symbols[0], symbols=symbols, interval=run["interval"],
            mode="sma" if mode in (None, pa.AUTO) else mode, short=run["short_window"], long=run["long_window"],
            strategy=None if auto else saved.get("strategy"), params=None if auto else saved.get("params"),
            selection=saved.get("selection"), ai_review=saved.get("ai_review"),
            scanner=pa._uses_scanner(reader, run_id), options=options,
            mixed=mixed, webull_paper=webull_paper,
            news_mode=saved.get("news_mode"), supervisor=saved.get("supervisor", False),
            chart_image=saved.get("chart_image", False), risk_overrides=saved.get("risk_overrides", {}),
            horizon=saved.get("horizon"), exit_profile=saved.get("exit_profile"),
            option_expiry_cutoff=saved.get("option_expiry_cutoff"),
            small_portfolio_options_override=bool(saved.get("small_portfolio_options_override", False)),
            universe=saved.get("universe"),
            gate_acknowledged=saved.get("gate_acknowledged"),
        )
    return pa.start_automation(db_path, settings, replace_paused=run_id)


def recover_downtime(db_path, *, since, now=None):
    """Engine start after downtime: check every running live run. Fails -> paused by the system with the
    reason; passes -> continues with re-seeded states. Returns [(run_id, outcome)]."""
    from .automation_engine import active_runs
    now = _now(now)
    down = duration((now - since).total_seconds())
    out, unsaved = [], []
    for run in active_runs(db_path):
        run_id = run["id"]
        try:
            result = feasibility(db_path, run_id, now=now, since=since)
            if result["outcome"] == "not_feasible":
                pause(db_path, run_id, actor="system", kind="auto_pause", now=now, at=_parse(result["since"]),
                      result=result, reason=f"Backend was down for {down}. " + " ".join(result["reasons"]))
            else:
                _apply(db_path, run_id, result, now=now, actor="system", kind="continue", require_paused=False)
            out.append((run_id, result["outcome"]))
        except Exception:
            log.exception("Downtime recovery failed for automation run %s", run_id)
            block_recovery_entries(db_path, run_id)
            try:
                pause(db_path, run_id, actor="system", kind="auto_pause", now=now, at=since,
                      reason="Backend downtime recovery could not reconcile this run. Review it before resuming.")
            except Exception:
                log.exception("Could not write recovery pause for automation run %s", run_id)
                unsaved.append(run_id)
            out.append((run_id, "not_feasible"))
    if unsaved:
        # Nothing on disk stops these runs yet. The caller keeps the old heartbeat, so a retry, or a restart, checks the
        # same gap again before any entry.
        raise RuntimeError(f"The recovery outcome of {len(unsaved)} automation run(s) could not be saved.")
    return out


def events(connection, run_id, limit=EVENT_LIMIT):
    """Public pause/resume history of a run, newest first (indexed)."""
    if not _has(connection, "automation_run_events"):
        return []
    rows = connection.execute("SELECT * FROM automation_run_events WHERE run=? ORDER BY at DESC, rowid DESC LIMIT ?",
                              (run_id, limit)).fetchall()
    out = []
    for row in rows:
        result = json.loads(row["feasibility_json"]) if row["feasibility_json"] else None
        context = json.loads(row["context_json"]) if row["context_json"] else {}
        out.append({"kind": row["kind"], "at": row["at"], "actor": row["actor"],
                    "elapsed_seconds": row["elapsed_seconds"],
                    "elapsed": None if row["elapsed_seconds"] is None else duration(row["elapsed_seconds"]),
                    "reason": row["reason"], "outcome": (result or {}).get("outcome"),
                    "label": (result or {}).get("label"), "changes": (result or {}).get("changes") or [],
                    "reasons": (result or {}).get("reasons") or [],
                    "cancelled_entries": context.get("cancelled_entries")})
    return out


def pause_state(connection, run):
    """The run's pause fields for automation_state (None while running)."""
    keys = run.keys()
    if "paused_at" not in keys or not run["paused_at"]:
        return None
    paused_at = _parse(run["paused_at"])
    return {"paused_at": run["paused_at"], "paused_by": run["paused_by"], "reason": run["pause_reason"],
            "elapsed_seconds": int((_now() - paused_at).total_seconds()) if paused_at else None}
