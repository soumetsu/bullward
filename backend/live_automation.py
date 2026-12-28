"""Live automation (Prompt 87 F), locked: runs, their arming, and the one engine that decides, protects and exits.

A run belongs to one connected Schwab account. It observes (records what it would have done) or is armed for one session
(sends). It buys one ticker at a time, whole shares of stocks and ETFs, only when the strategy of that ticker passes the full
evidence bar, and is flat before the close. No model and no news is asked anywhere. The rules are ``signal_core``'s; every order
goes through ``live_execution.submit_for_run``, which has the locks. SQLite work runs in threads, and no transaction is open
during a request."""
import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from hashlib import sha256
import json
import logging
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException

from . import bar_reads, costs, exits, live_execution as live, risk, schwab, signal_core
from .candles import load_observed_minutes
from .imports import _reading
from .market_bars import merge_minutes
from .observations import SOURCE
from .paper import stamp, transaction
from .recommend import qualified
from .run_pause import previous_sessions
from .timeframes import EASTERN, aggregate_candles, session_bounds

log = logging.getLogger("bullward.live_automation")

INTERVALS = ("1m", "5m", "15m", "1h")           # scalp and intraday: nothing is held overnight
MAX_TICKERS = 5
# name: (default, most). The account's own limits apply on top.
CAPS = dict(risk_pct=("0.25", "1"), position_pct=("10", "100"), loss_pct=("1", "3"), max_entries=(3, 10), max_losing=(3, 10))
ARM = "ARM AUTOMATION"

PASS_SECONDS = 2
READ_SECONDS = 5                                # between two reads of an account with an unfinished lot
MANUAL_LOSS_READ_SECONDS = 30
ENTRY_FROM, ENTRY_UNTIL = timedelta(minutes=15), timedelta(minutes=30)          # after the open, before the close
FLATTEN, LAST_CALL = timedelta(minutes=15), timedelta(minutes=2)                # before the close
ENTRY_WAIT, CANCEL_AGAIN = timedelta(seconds=20), timedelta(seconds=30)
NO_BARS = timedelta(seconds=60)                 # how long the prices of a completed candle may take to arrive
UNPROTECTED = live.UNREAD
NEW_FILL_UNPROTECTED = timedelta(seconds=15)
STOP_MISSED = timedelta(seconds=10)             # below the stop at Schwab without a fill
RETRY = timedelta(seconds=30)                   # after a refused exit
PROTECT_ESCALATE_AFTER = 3
PROTECT_RETRY_SECONDS = (5, 10, 20, 40, 80, 160, 300)
CHASE = Decimal("1.0005")
CENT = Decimal("0.01")
SPLIT = Decimal("0.01")                         # change of the average price overnight
KEEP = timedelta(days=90)
SPAN_DAYS = {"1m": 5, "5m": 10, "15m": 27, "1h": 85}        # warm-up, as paper reads it
BARS = 400
MICRO = timedelta(microseconds=1)
RESTING = ("accepted", "working", "partial")
SIGN_IN_MARGIN = timedelta(hours=1)


def _now():
    return datetime.now(UTC)


def _time(text):
    return datetime.fromisoformat(text)


def _day(moment):
    return moment.astimezone(EASTERN).date()


def _midnight(moment):
    return datetime.combine(_day(moment), datetime.min.time(), EASTERN)


def _et(moment):
    return live.et(moment, _now())


# ------------------------------------------------------------------------------- evidence and settings

def _evidence(db, symbol, interval, now):
    return qualified(db, symbol, exits.horizon_for_interval(interval), interval, now)


def _found(db, run, now):
    return [(item, _evidence(db, item["symbol"], item["interval"], now)) for item in json.loads(run["settings"])["tickers"]]


def _parts(found):
    return [[item["symbol"], item["interval"], row["qualified"] and [
        row[name] for name in ("evidence_id", "strategy", "params", "entry_rule", "exit_profile")]] for item, row in found]


def evidence_of(db, run, now):
    """What an arming stands on for each ticker."""
    return _parts(_found(db, run, now))


def _caps(limits):
    """{name: (default, most)} for an account with these limits."""
    most = {name: Decimal(limit) for name, (_, limit) in CAPS.items()}
    if limits:
        most["position_pct"] = min(most["position_pct"], Decimal(limits["max_position_pct"]))
        most["loss_pct"] = min(most["loss_pct"], Decimal(limits["daily_loss_pct"]))
    return {name: (min(Decimal(default), most[name]), most[name]) for name, (default, _) in CAPS.items()}


def check_settings(limits, given):
    """The complete settings of a run. ``limits`` are the account's own, or None when it has none yet."""
    chosen, caps = {}, _caps(limits)
    tickers = [dict(symbol=item["symbol"], interval=item["interval"]) for item in given["tickers"]]
    if len({item["symbol"] for item in tickers}) != len(tickers):
        raise HTTPException(422, "Name each ticker once.")
    for name, (default, most) in caps.items():
        value = default if given.get(name) is None else Decimal(given[name])
        if value > most:
            raise HTTPException(422, f"{LABELS[name]} can be at most {most:f}{'%' if name.endswith('_pct') else ''} for this account.")
        chosen[name] = f"{value.normalize():f}" if name.endswith("_pct") else int(value)
    return dict(tickers=tickers, **chosen)


LABELS = dict(risk_pct="The risk per trade", position_pct="The size of a position", loss_pct="The loss limit per session",
              max_entries="The number of buys per session", max_losing="The number of losing trades in a row")


def _hash(settings):
    return sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------------------- runs and the owner's controls

def _run(db, profile, run):
    row = db.execute("SELECT * FROM live_automation_runs WHERE id=? AND profile=?", (run, profile)).fetchone()
    if row is None:
        raise HTTPException(404, "Live run not found.")
    return row


def _going(db, profile, run):
    row = _run(db, profile, run)
    if row["state"] == "stopped":
        raise HTTPException(409, "This run was stopped. Set up a new one.")
    return row


def _set_state(db, run, state, cause):
    """An arming ends with every change of state."""
    live.disarm(db, run["id"], cause)
    if run["state"] != state:
        now = stamp(_now())
        db.execute("""UPDATE live_automation_runs SET state=?, reason=?, since=CASE ? WHEN 'running' THEN ? ELSE since END,
                      updated_at=? WHERE id=?""", (state, None if state == "running" else cause, state, now, now, run["id"]))
        live.note_run(db, run["id"], f"{run['state']} -> {state}", cause)


def _same_settings(row, seen, problem):
    if row["settings_hash"] != seen:
        raise HTTPException(409, problem)


def _account(db, profile, account):
    row = live.run_account(db, dict(profile=profile, account=account))
    if problem := live.untradable(row):
        raise HTTPException(409, problem)
    return row


def preview(path, profile, account, given):
    """Whether a setup is valid, and for each ticker the strategy it would use or why there is none."""
    with _reading(path) as db:
        row, now = _account(db, profile, account), _now()
        settings = check_settings(live.limits_of(db, row["id"]), given)
        return dict(settings=settings, settings_hash=_hash(settings), tickers=[
            _ticker(item, _evidence(db, item["symbol"], item["interval"], now)) for item in settings["tickers"]])


def create(path, profile, account, given):
    """A new run always observes."""
    with transaction(path) as db:
        row = _account(db, profile, account)
        if db.execute("SELECT 1 FROM live_automation_runs WHERE account=? AND state<>'stopped'", (account,)).fetchone():
            raise HTTPException(409, "This account has a live run already. Change or stop that one.")
        settings, now, run = check_settings(live.limits_of(db, row["id"]), given), stamp(_now()), "la_" + uuid4().hex
        db.execute("""INSERT INTO live_automation_runs (id, profile, account, settings, settings_hash, since, created_at, updated_at)
                      VALUES (?,?,?,?,?,?,?,?)""", (run, profile, account, json.dumps(settings), _hash(settings), now, now, now))
        live.note_run(db, run, "created -> running", "The owner set up the run.")
    return _shown(path, profile, run)


def update(path, profile, run, given):
    with transaction(path) as db:
        row = _going(db, profile, run)
        _same_settings(row, given["settings_hash"], "The settings of this run changed in the meantime. Look at them again before you save.")
        settings = check_settings(live.limits_of(db, row["account"]), given)
        if _hash(settings) != row["settings_hash"]:
            live.disarm(db, run, "The settings changed.")
            db.execute("UPDATE live_automation_runs SET settings=?, settings_hash=?, updated_at=? WHERE id=?",
                       (json.dumps(settings), _hash(settings), stamp(_now()), run))
            live.note_run(db, run, "settings", json.dumps(settings))
    return _shown(path, profile, run)


def pause(path, profile, run):
    return _control(path, profile, run, "paused", "The owner paused the run.")


def resume(path, profile, run):
    return _control(path, profile, run, "running", "The owner resumed the run.")


def _control(path, profile, run, state, cause):
    with transaction(path) as db:
        _set_state(db, _going(db, profile, run), state, cause)
    return _shown(path, profile, run)


def disarm(path, profile, run):
    with transaction(path) as db:
        live.disarm(db, _run(db, profile, run)["id"], "The owner ended the arming.")
    return _shown(path, profile, run)


def stop(path, profile, run, lot):
    """No more entries. The lot stays with the engine until it is sold (``keep``), or becomes the owner's (``hand_over``)."""
    handed = {}
    with transaction(path) as db:
        row = _run(db, profile, run)
        _set_state(db, row, "stopped", "The owner stopped the run.")
        if lot == "hand_over" and (held := _lot_in(db, row)):
            live.take_over(db, row["account"], "The owner stopped the run and took the position over.")
            handed = dict(handed_over=dict(symbol=held["symbol"]))
    return {**_shown(path, profile, run), **handed}


def off(path, profile):
    """No more buys: every run is paused. Lots keep their stops and exits, and manual trading is not touched."""
    with transaction(path) as db:
        for row in db.execute("SELECT * FROM live_automation_runs WHERE profile=? AND state='running'", (profile,)).fetchall():
            _set_state(db, row, "paused", "The owner stopped all new buys.")
    return status(path, profile)


def settle(path, profile, lot, typed):
    """The owner takes a lot over: automation sends nothing more for it, and what rests at Schwab stays there."""
    with transaction(path) as db:
        row = db.execute("""SELECT l.* FROM live_automation_lots l JOIN live_automation_runs r ON r.id=l.run
                            WHERE l.id=? AND r.profile=?""", (lot, profile)).fetchone()
        if row is None:
            raise HTTPException(404, "Position not found.")
        if row["state"] in ("closed", "handed_over") and not row["left_behind"]:
            raise HTTPException(409, f"This position is {row['state'].replace('_', ' ')} already.")
        if live.words(typed) != live.hand_over_text(row):
            raise HTTPException(422, f"Type {live.hand_over_text(row)} to take this position over. "
                                     f"{row['left_behind'] or live.hand_over_note(db, row)}")
        if row["left_behind"]:
            db.execute("UPDATE live_automation_lots SET left_behind=NULL, updated_at=? WHERE id=?", (stamp(_now()), lot))
            live.note_run(db, row["run"], "settled", "The owner took the position over.", lot)
        else:
            live.take_over(db, row["account"], "The owner took the position over.")
    return _shown(path, profile, row["run"])


def held(path, profile):
    """Every position that automation made and that the account may still hold, for the kill switch and the list of positions, or
    None when that cannot be read. ``automation``: it still looks after it. It never raises: the switch has to work."""
    try:
        with _reading(path) as db:
            accounts = dict(db.execute("SELECT id, name FROM live_accounts WHERE profile=?", (profile,)).fetchall())
            found, coming = [], live.unsettled_buys(db)
            for lot in db.execute(f"""SELECT * FROM live_automation_lots WHERE account IN ({','.join('?' * len(accounts))})
                                      AND ({live.UNFINISHED_LOT} OR state='handed_over' AND remaining>0 OR id IN ({','.join('?' * len(coming))}))
                                      ORDER BY created_at DESC""", (*accounts, *coming)).fetchall():
                orders, automation = _orders(db, lot["id"]), lot["state"] in ("opening", "open", "closing")
                shares = lot["remaining"] if lot["state"] == "handed_over" else live.shares_of(lot, orders)
                if not shares and not live.can_still_fill(lot, orders):
                    continue
                text = ("It is yours, and automation has no order for it." if lot["state"] == "handed_over" and all(
                    row["state"] in live.FINAL for row in orders) else live.hand_over_note(db, lot, given=not automation))
                found.append(dict(lot=lot["id"], account=lot["account"], name=accounts[lot["account"]], symbol=lot["symbol"],
                                  quantity=shares, automation=automation, lost=lot["state"] == "lost_track", bought_at=lot["opened_at"] or lot["created_at"], text=text))
            return found
    except Exception:
        log.exception("The positions that automation made could not be read.")
        return None


def _left_behind(db, now):
    """The lots that automation let go of and that still have a warning, until the next session starts."""
    return [lot for lot in db.execute("SELECT * FROM live_automation_lots WHERE state='handed_over' AND left_behind IS NOT NULL")
            if now < _opens_after(_time(lot["closed_at"]))]




def _session(now):
    """(open, close) of the session that is open or still to come today, or None."""
    bounds = session_bounds(_day(now))
    return bounds if bounds and now < bounds[1] else None


def _sign_in_ends():
    text = schwab.get_client().status().get("refresh_expires_at")
    return _time(text) if text else None


def arm(path, profile, run, settings_hash, typed):
    """Let the run send orders for the rest of this session. Repeating it changes nothing."""
    ends = _sign_in_ends()
    with transaction(path) as db:
        now, row = _now(), _going(db, profile, run)
        account, evidence = live.run_account(db, row), evidence_of(db, row, now)
        _same_settings(row, settings_hash, "The settings of this run changed. Look at them again before you arm it.")
        if live.words(typed) != (wanted := live.phrase(ARM, account)):
            raise HTTPException(422, f"Type {wanted} to arm this run.")
        if closed := [lock for lock in live.run_locks(path, db, account, row, evidence, arming=False) if not lock["open"]]:
            raise HTTPException(423, dict(message="The run was not armed. These locks are closed.", locks=closed))
        session, token = _session(now), live.arming_hash(db, account, row, evidence)
        if not (row["mode"] == "armed" and row["armed_hash"] == token and now < _time(row["armed_until"])):
            if not session or now >= session[1] - ENTRY_UNTIL:
                raise HTTPException(409, "No buys are left in today's session. Arm the run on the next trading day.")
            if ends is None or ends < session[1] - FLATTEN + SIGN_IN_MARGIN:
                raise HTTPException(409, "The Schwab sign-in ends too close to the end of this session. Connect Schwab again first.")
            db.execute("UPDATE live_automation_runs SET mode='armed', armed_at=?, armed_until=?, armed_hash=?, updated_at=? WHERE id=?",
                       (stamp(now), stamp(session[1]), token, stamp(now), run))
            db.execute("UPDATE live_automation_signals SET record=json_set(record, '$.reseed', json('true')) WHERE run=?", (run,))
            live.note_run(db, run, "not armed -> armed", f"The owner armed the run until {_et(session[1])}.")
    return _shown(path, profile, run)


def recover(path):
    """At every start, after the gateway's own recovery: every run observes again."""
    with transaction(path) as db:
        for row in db.execute("SELECT id FROM live_automation_runs WHERE mode='armed'").fetchall():
            live.disarm(db, row["id"], "Bullward started again.")


def _prune(db):
    """Old decisions without an order go."""
    db.execute("DELETE FROM live_automation_jobs WHERE outcome<>'ordered' AND created_at<?", (stamp(_now() - KEEP),))


def _end_armings(db):
    """A kill, wherever it is set, ends every arming: when the reason goes, nothing buys again by itself."""
    if reason := live.kill_reason(db):
        for row in db.execute("SELECT id FROM live_automation_runs WHERE mode='armed'").fetchall():
            live.disarm(db, row["id"], reason)


def _work(db, *more):
    """The runs that need the engine: those not stopped, and those with an unfinished lot. ``more`` are ids to add."""
    return db.execute(f"""SELECT * FROM live_automation_runs WHERE state<>'stopped' OR id IN ({','.join('?' * len(more))})
                          OR id IN (SELECT run FROM live_automation_lots WHERE {live.UNFINISHED_LOT})""", more).fetchall()


def symbols(path):
    """The tickers whose prices the backend has to fetch for live runs. A failed read never stops the feeds of paper trading."""
    try:
        with _reading(Path(path)) as db:
            running = {item["symbol"] for run in _work(db) if run["state"] != "stopped" for item in json.loads(run["settings"])["tickers"]}
            return running | {row["symbol"] for row in db.execute(f"SELECT symbol FROM live_automation_lots WHERE {live.UNFINISHED_LOT}")}
    except sqlite3.Error:
        log.exception("The tickers of the live runs could not be read.")
        return set()


# ------------------------------------------------------------------------------- prices on record

def _bars(db, path, symbol, interval, start, end):
    """The completed candles up to this one, as paper builds them. Recorded test prices never count."""
    since = start - timedelta(days=SPAN_DAYS[interval])
    if db.execute("""SELECT 1 FROM observations WHERE source=? AND ticker=? AND received_at_utc>=? AND received_at_utc<=?
                     AND source_message_json ->> '$.test_data' = 1 LIMIT 1""", (SOURCE, symbol, stamp(since), stamp(end))).fetchone():
        return []
    minutes, _ = load_observed_minutes(path, symbol, as_of=end, received_from=since, connection=db)
    minutes = merge_minutes(db, symbol, minutes, "RTH", end, end, since=since)
    return [row["candle"] for row in aggregate_candles(minutes, interval, end) if row["ended"]][-BARS:]


async def _quote(symbol):
    try:
        return (await schwab.get_client().quotes([symbol], for_order=True)).get(symbol)
    except schwab.SchwabError:
        return None


def _bid(quote, now):
    """The bid when it can be sold into, or None: no quote, an old one (as in a halt), or a delayed one."""
    limits = replace(risk.STOCK_LIMITS, max_quote_age_ms=bar_reads.EXIT_QUOTE_MAX_AGE_MS)
    if not quote or risk.check_quote_age(quote, now, limits)[0]:
        return None
    return Decimal(str(quote["bid"])) if quote["bid"] and quote["bid"] > 0 else None


def _event(now, symbol):
    """The calendar's word for this moment, or None when its file cannot be read."""
    try:
        return exits.event_state(now, symbol, exits.load_event_calendar())
    except (OSError, ValueError, KeyError):
        return None


# ------------------------------------------------------------------------------- the candle that just ended

def _ended(now, interval):
    """(start, end) of the newest completed candle, while it is young enough to trade."""
    bounds = session_bounds(_day(now))
    if not bounds or now < bounds[0]:
        return None
    found = signal_core.candle_bounds(min(now, bounds[1] - MICRO), interval)
    if found[1] > now:
        found = signal_core.candle_bounds(found[0] - MICRO, interval)
    return found if found and now - found[1] <= live.SIGNAL_AGE else None


def _before(start, interval):
    """The start of the candle before this one, over the end of a session too."""
    found = signal_core.candle_bounds(start - MICRO, interval)
    if not found:
        earlier = previous_sessions(start)
        found = signal_core.candle_bounds(earlier[0][1] - MICRO, interval) if earlier else None
    return found and found[0]


def _candle(moment):
    return f"{moment:%Y-%m-%dT%H:%M:%SZ}"


def _lot_in(db, run):
    lot = live.lot_of(db, run["account"])
    return lot if lot and lot["run"] == run["id"] else None


def _due(db, run, now):
    """[(symbol, interval, start, end)] to decide now: the run's tickers while it runs, and always that of its lot."""
    lot = _lot_in(db, run)
    wanted = {item["symbol"]: item["interval"] for item in json.loads(run["settings"])["tickers"]} if run["state"] == "running" else {}
    if lot:
        wanted[lot["symbol"]] = lot["interval"]
    found = []
    for symbol, interval in wanted.items():
        bounds = _ended(now, interval)
        if bounds and bounds[1] > _time(run["since"]) and not db.execute(
                "SELECT 1 FROM live_automation_jobs WHERE run=? AND symbol=? AND interval=? AND candle=?",
                (run["id"], symbol, interval, _candle(bounds[0]))).fetchone() and (
                now - bounds[1] >= NO_BARS or bar_reads.due_buckets(db, symbol, interval, now, since=_time(run["since"]),
                                                                    max_age=live.SIGNAL_AGE)):
            found.append((symbol, interval, *bounds))
    return found


def _still_armed(db, run):
    """The run as it is now. An arming that something ended does not stay on the page."""
    now, row = _now(), db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run["id"],)).fetchone()
    if row["mode"] == "armed" and (problem := live.arming_problem(db, live.run_account(db, row), row, evidence_of(db, row, now))):
        live.disarm(db, row["id"], problem)
        row = db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run["id"],)).fetchone()
    return row


def _job(db, job, **values):
    """An order that was sent stays what it is."""
    db.execute(f"UPDATE live_automation_jobs SET {', '.join(f'{name}=?' for name in values)} WHERE id=? AND outcome<>'ordered'",
               (*values.values(), job))


def _decide(path, run, symbol, interval, start, end):
    """Write the job, so that a candle is decided once, then evaluate it. The job's id when it says buy, else None."""
    now, candle = _now(), _candle(start)
    with transaction(path) as db:
        job = db.execute("""INSERT OR IGNORE INTO live_automation_jobs (run, symbol, interval, candle, ended_at, mode, reason, created_at)
                            VALUES (?,?,?,?,?,?,'This decision was interrupted.',?) RETURNING id""",
                         (run["id"], symbol, interval, candle, stamp(end), run["mode"], stamp(now))).fetchone()
    if job is None:
        return None
    job = job["id"]
    with _reading(path) as db:
        lot, found = _lot_in(db, run), _evidence(db, symbol, interval, now)
        lot = lot if lot and lot["symbol"] == symbol else None
        bars = _bars(db, path, symbol, interval, start, end) if found["qualified"] or lot else None
        saved = db.execute("SELECT * FROM live_automation_signals WHERE run=? AND symbol=?", (run["id"], symbol)).fetchone()
        left = db.execute("SELECT max(closed_at) FROM live_automation_lots WHERE account=? AND symbol=? AND bought>0",
                          (run["account"], symbol)).fetchone()[0]
    record, values = None, dict(decision="none", reason=found.get("reason") or "")
    if bars is not None and (not bars or bars[-1]["timestamp"] != candle):
        values = dict(decision="none", outcome="refused", reason="No completed bar arrived for this candle.")
    elif bars:
        before = _before(start, interval)
        result = signal_core.evaluate_strategies(
            bars=bars, candle=candle, interval=interval, active=[found] if found["qualified"] else [],
            positions=[dict(id=lot["id"], strategy=lot["strategy"], params=json.loads(lot["params"]), status="open", direction="long",
                            profile=True)] if lot else [],
            previous=json.loads(saved["record"]) if saved else None, exited_at=left and _time(left), risk_level="balanced",
            reseed=not saved or before is None or saved["candle"] < _candle(before))
        record, decision = result.record, result.decision
        buy = decision["direction"] == "up" and not lot
        values = dict(decision="buy" if buy else "none", reason="This buy was interrupted." if buy else decision["reason"],
                      facts=json.dumps(dict(close=bars[-1]["close"], why=decision["reason"], regime=record["regime"],
                                            signals={name: item["signal"] for name, item in result.signals.items()})))
        if found["qualified"]:
            values.update(strategy=found["strategy"], params=json.dumps(found["params"] or {}), evidence=found["evidence_id"])
    with transaction(path) as db:
        _job(db, job, **values)
        if record:
            db.execute("""INSERT INTO live_automation_signals (run, symbol, candle, record, updated_at) VALUES (?,?,?,?,?)
                          ON CONFLICT(run, symbol) DO UPDATE SET candle=excluded.candle, record=excluded.record,
                          updated_at=excluded.updated_at""", (run["id"], symbol, candle, json.dumps(record), stamp(now)))
    return job if values["decision"] == "buy" else None


class Refused(Exception):
    """Why a signal becomes no order."""


def _today(db, run, now):
    """Account session counters, including previous runs. The losing streak remains specific to the run."""
    rows = live.automation_days(db, run["account"], _day(now).isoformat())
    day = dict(entries=sum(row["entries"] for row in rows), realized=str(sum(Decimal(row["realized"]) for row in rows)),
               losing=next((row["losing"] for row in rows if row["run"] == run["id"]), 0),
               stopped=next((row["stopped"] for row in rows if row["stopped"]), None))
    midnight = stamp(_midnight(now).astimezone(UTC))
    if lost := db.execute("""SELECT symbol, state FROM live_automation_lots WHERE account=? AND realized IS NULL
                             AND (closed_at IS NULL OR closed_at>=?)
                             AND (state='closed' AND bought>0 OR state IN ('lost_track', 'handed_over'))""",
                          (run["account"], midnight)).fetchone():
        day.update(realized=None, stopped=day["stopped"] or dict(
            closed=f"Schwab did not state the price of a sale of {lost['symbol']}, so the result of the day is not known.",
            handed_over=f"{lost['symbol']} is yours now, so automation does not know the result of the day.",
            lost_track=f"Automation lost track of {lost['symbol']}, so it does not know the result of the day.")[lost["state"]])
    return day


def _would_have(db, run, now):
    """The buys an observing run would have made today, newest first."""
    return db.execute("""SELECT * FROM live_automation_jobs WHERE run=? AND outcome='would_order' AND outcome<>'ordered' AND created_at>=?
                         ORDER BY created_at DESC""", (run["id"], stamp(_midnight(now).astimezone(UTC)))).fetchall()


def _may_enter(db, run, symbol, now):
    """The refusals that need no broker, in the order of the design. The cooldown is the evaluation's own."""
    opened, closed = session_bounds(_day(now))
    config, day = json.loads(run["settings"]), _today(db, run, now)
    if not opened + ENTRY_FROM <= now < closed - ENTRY_UNTIL:
        raise Refused(f"Buys are made from {_et(opened + ENTRY_FROM)} to {_et(closed - ENTRY_UNTIL)}.")
    entries = day["entries"] + (len(_would_have(db, run, now)) if run["mode"] == "observe" else 0)
    if entries >= config["max_entries"]:
        raise Refused(f"The run has used its {config['max_entries']} buys for today.")
    if lot := live.lot_of(db, run["account"]):
        raise Refused(f"Automation still manages {lot['symbol']}. It holds one position at a time.")
    if day["stopped"]:
        raise Refused(day["stopped"])
    if _event(now, symbol) != "none":
        raise Refused("An event of the calendar is going on, or the calendar cannot be read.")


def _loss_reached(config, realized, equity):
    return realized <= -equity * Decimal(config["loss_pct"]) / 100


def _stop_day(db, run, now, reason):
    db.execute("""INSERT INTO live_automation_days (run, session, stopped) VALUES (?,?,?)
                  ON CONFLICT(run, session) DO UPDATE SET stopped=excluded.stopped""", (run["id"], _day(now).isoformat(), reason))
    live.note_run(db, run["id"], "no more buys today", reason)


def _plan(db, path, run, job, facts, quote, now):
    """The order, its stop and its exit rules, from facts read just now."""
    symbol, interval, config = job["symbol"], job["interval"], json.loads(run["settings"])
    if problem := live.not_flat(db, run["id"], facts, symbol):
        raise Refused(problem)
    if facts.balances is None or not facts.balances.equity or facts.balances.equity <= 0:
        raise Refused("The balances of the account could not be read.")
    found = _evidence(db, symbol, interval, now)
    if not found["qualified"] or found["evidence_id"] != job["evidence"]:
        raise Refused(found.get("reason") or "The evidence of this ticker changed since the candle.")
    gates = risk.entry_gates(quote or {}, now=now, limits=risk.stock_limits_for(exits.horizon_for_interval(interval)))
    if not quote or not gates.ok:
        raise Refused(" ".join(reason.message for reason in gates.reasons) or "No current quote is available.")
    ask, balances, limits = Decimal(str(quote["ask"])), facts.balances, live.limits_of(db, run["account"])
    limit = max(ask, (ask * CHASE).quantize(CENT, ROUND_FLOOR)).quantize(CENT, ROUND_CEILING)
    if limit < 1:
        raise Refused("Automation does not trade stocks below $1.")
    cash = [balances.buying_power] + ([balances.settled_cash] if facts.account_type != "margin" else [])
    if None in cash:
        raise Refused("Schwab does not state how much cash can be used.")
    profile = replace(exits.ExitProfile.from_dict(found["exit_profile"]), flatten="session_close")
    start = _time(job["candle"])
    size = signal_core.stock_sizing(
        bars=_bars(db, path, symbol, interval, start, _time(job["ended_at"])), candle=job["candle"], close=float(limit),
        equity=balances.equity, cash=max(Decimal(0), min(cash)), profile=profile, friction=costs.fill_friction(symbol, float(limit), now),
        settings=dict(risk_pct=float(Decimal(config["risk_pct"]) / 100), max_position_pct=float(Decimal(config["position_pct"]) / 100)))
    if size.stop_basis != "atr":
        raise Refused("There is no usable average range yet, so the stop cannot be placed.")
    stop = (limit - Decimal(str(size.stop_distance))).quantize(CENT, ROUND_CEILING)
    quantity = size.quantity
    if limits:
        quantity = min(quantity, int(Decimal(limits["max_order_notional"]) / limit))
    if quantity < 1:
        raise Refused(size.reason or "The limits of the account allow less than one share.")
    if stop >= limit:
        raise Refused("The average range is too small for a stop.")
    state = replace(exits.open_state(profile, "long", float(limit), quantity, size.atr), stop=float(stop),
                    initial_risk_per_unit=float(limit - stop))
    planned = dict(quantity=quantity, limit=f"{limit:f}", stop=f"{stop:f}", exit_profile=profile.to_dict(),
                   exit_state=dict(state=state.to_dict(), atr=size.atr, tried=0))
    return live.ticket("buy", symbol, quantity, "limit", limit, None, "day", "normal", None), planned, (limit - stop) * quantity


# ------------------------------------------------------------------------------- the lot and its orders

_orders, _alive, _covered = live.lot_orders, live.alive, live.covered


def _sold(orders):
    return [row for row in orders if row["purpose"] != "entry"]


def _asked(row):
    """Whether Schwab was asked to cancel it so recently that the next reads still have to say what came of it."""
    return row["cancel_requested_at"] is not None and _now() - _time(row["cancel_requested_at"]) < CANCEL_AGAIN


def _unanswered(row):
    """Whether it was sent, or its cancel was asked for, so recently that the next reads still have to say what came of it."""
    at = row["cancel_requested_at"] or (None if row["state"] in ("working", "partial") else row["dispatched_at"])
    return at is not None and _now() - _time(at) < CANCEL_AGAIN


def _filled(row):
    return Decimal(row["filled_quantity"] or 0)


def _set(db, lot, change=None, cause="", **values):
    """Update a lot that is still ours. A change of state goes to the audit trail."""
    values["updated_at"] = stamp(_now())
    if db.execute(f"UPDATE live_automation_lots SET {', '.join(f'{name}=?' for name in values)} WHERE id=? AND {live.UNFINISHED_LOT}",
                  (*values.values(), lot["id"])).rowcount and change:
        live.note_run(db, lot["run"], f"{lot['state']} -> {change}", cause, lot["id"])
    return db.execute("SELECT * FROM live_automation_lots WHERE id=?", (lot["id"],)).fetchone()


def _save_protection_retry(db, lot, retry):
    if retry:
        updated = db.execute(f"""UPDATE live_automation_lots SET exit_state=json_set(exit_state, '$.protection_retry', json(?))
                                  WHERE id=? AND {live.UNFINISHED_LOT}""", (json.dumps(retry), lot["id"])).rowcount
        if updated and retry["failures"] == PROTECT_ESCALATE_AFTER:
            live.note_run(db, lot["run"], "protection needs attention", retry["reason"], lot["id"])
    else:
        db.execute("UPDATE live_automation_lots SET exit_state=json_remove(exit_state, '$.protection_retry') WHERE id=?",
                   (lot["id"],))


def _outside(db, run, lot, facts):
    return live.outside_orders(db, run["id"], facts, lot["symbol"], _midnight(_time(lot["created_at"])), lot["id"])


def _lost(db, run, lot, orders, facts, now):
    """What this complete read shows that automation did not do, or None."""
    symbol = lot["symbol"]
    for row in _sold(orders):
        if row["state"] == "cancelled" and row["cancel_requested_at"] is None and not (row["last"] or "").startswith("The owner stated"):
            return f"{'The stop' if row['purpose'] == 'protect' else 'A sell order'} was cancelled or replaced, and not by automation."
    if any(row["state"] in ("unknown", "dispatching") for row in orders):
        return None         # its shares and its line in Schwab's list cannot be told apart yet
    if _outside(db, run, lot, facts):
        return f"There is an order in {symbol} that automation did not place for this position."
    shares, average = live.holding(facts, symbol)
    if shares is not None and shares > lot["bought"]:
        return f"The account holds {shares:f} {symbol}, more than the {lot['bought']} that automation bought."
    changed = max(_time(row["updated_at"]) for row in orders)
    if facts.begun - changed > live.POSITIONS_LAG and shares != lot["remaining"]:
        return (f"The account holds {'an unclear number of' if shares is None else f'{shares:f}'} {symbol}, and automation expects "
                f"{lot['remaining']}.")
    if lot["session"] < _day(now).isoformat() and average and lot["average_price"] and abs(
            average / Decimal(lot["average_price"]) - 1) > SPLIT:
        return f"The average price of {symbol} changed overnight, as after a split."
    return None


def _open_lot(db, lot, entry, bought, average):
    """The real price and quantity replace the planned ones. The stop keeps its distance."""
    exit_state = json.loads(lot["exit_state"])
    reported = entry["average_price"] or average
    price = Decimal(reported or entry["limit_price"])
    state = signal_core.requantify(signal_core.rebase_state(exit_state["state"], float(price)), bought)
    stop = Decimal(str(state.stop)).quantize(CENT, ROUND_CEILING)
    exit_state["state"] = replace(state, stop=float(stop)).to_dict()
    exit_state["first_fill_seen_at"] = stamp(_now())
    state_name = "opening" if entry["state"] in RESTING else "open"
    detail = f" at {price:f}." if reported is not None else ". Execution price is pending."
    return _set(db, lot, state_name, f"{bought} of {lot['ordered']} bought{detail}", state=state_name, bought=bought, remaining=bought,
                average_price=f"{price:f}" if reported is not None else None, stop_price=f"{stop:f}", exit_state=json.dumps(exit_state),
                opened_at=entry["dispatched_at"], note=None)


def _grow_lot(db, lot, entry, bought):
    """More of the buy filled after the lot was opened."""
    live.note_run(db, lot["run"], "bought more", f"{bought} of {lot['ordered']} in all.", lot["id"])
    return _set(db, lot, bought=bought, remaining=lot["remaining"] + bought - lot["bought"],
                average_price=entry["average_price"] or lot["average_price"])


def _close_lot(db, run, lot, orders, reason, now):
    """Book the result. Several losses in a row pause the run, and a result nobody knows ends its day (``_today``)."""
    sells = [row for row in _sold(orders) if _filled(row)]
    realized = None
    if lot["bought"] and lot["average_price"] and all(row["average_price"] for row in sells):
        realized = sum(_filled(row) * Decimal(row["average_price"]) for row in sells) - lot["bought"] * Decimal(lot["average_price"])
    shown = "nothing was bought" if not lot["bought"] else "result unknown" if realized is None else f"result {realized:.2f}"
    after = _set(db, lot, "closed", f"{reason}: {shown}.", state="closed", closed_at=stamp(now), remaining=0, exit_reason=reason, note=None,
                 realized=realized is not None and f"{realized:.2f}" or None, fees=f"{live.STOCK_COMMISSION:f}")
    if realized is None:
        return after
    config = json.loads(run["settings"])
    last = db.execute("""SELECT realized FROM live_automation_lots WHERE run=? AND state='closed' AND realized IS NOT NULL AND closed_at>=?
                         ORDER BY closed_at DESC LIMIT ?""", (run["id"], run["since"], config["max_losing"])).fetchall()
    losing = next((index for index, row in enumerate(last) if Decimal(row[0]) >= 0), len(last))
    booked = db.execute("SELECT realized FROM live_automation_days WHERE run=? AND session=?", (run["id"], _day(now).isoformat())).fetchone()
    db.execute("""INSERT INTO live_automation_days (run, session, realized, losing) VALUES (?,?,?,?) ON CONFLICT(run, session)
                  DO UPDATE SET realized=excluded.realized, losing=excluded.losing""",
               (run["id"], _day(now).isoformat(), f"{Decimal(booked['realized'] if booked else 0) + realized:.2f}", losing))
    if losing >= config["max_losing"] and run["state"] == "running":
        _set_state(db, run, "paused", f"{losing} losing trades in a row.")
    return after


UNMATCHED = "Schwab shows shares or an order that cannot be matched to this buy for certain."


def _follow(path, run, facts):
    """Bring the lot up to date with a new read. Returns (lot or None when it is over, its orders, whether the read matches)."""
    now, complete = _now(), live.complete(facts)
    fits = complete
    with _reading(path) as db:
        day = _today(db, run, now)
    with transaction(path) as db:
        run = db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run["id"],)).fetchone()      # the owner may have acted
        lot = _lot_in(db, run)
        if lot is None or lot["state"] == "lost_track":
            return None, [], False
        orders = _orders(db, lot["id"])
        shares, average = live.holding(facts, lot["symbol"]) if complete else (None, None)
        entry = orders[0]
        bought = int(_filled(entry))
        if lot["state"] == "opening":
            if entry["state"] in live.FINAL and not bought and not lot["bought"]:
                _close_lot(db, run, lot, orders, "not_filled", now)
                return None, orders, True
            if entry["state"] == "unknown" and complete and not bought and not lot["bought"]:
                outside = _outside(db, run, lot, facts)
                if shares and shares <= lot["ordered"] and not outside:
                    bought = int(shares)        # it was flat before, so these are the lost order's
                elif shares or outside:
                    lot, fits = _set(db, lot, note=UNMATCHED), False
            if not bought and not lot["bought"]:
                return _set(db, lot, checked_at=stamp(facts.begun)) if fits else lot, orders, complete
            if not lot["bought"]:
                lot = _open_lot(db, lot, entry, bought, average)
            elif bought > lot["bought"]:
                lot = _grow_lot(db, lot, entry, bought)
            if lot["state"] == "opening" and entry["state"] in live.FINAL:
                lot = _set(db, lot, "open", "The entry order ended.", state="open")
        elif bought > lot["bought"]:
            lot = _grow_lot(db, lot, entry, bought)
        if not lot["average_price"] and (reported := entry["average_price"] or average):
            data = json.loads(lot["exit_state"])
            before = data["state"]
            state = signal_core.rebase_state(before, float(reported))
            stop = max(Decimal(lot["stop_price"]), Decimal(str(state.stop)).quantize(CENT, ROUND_CEILING))
            data["state"] = replace(state, stop=float(stop), high_water=max(state.high_water, before["high_water"])).to_dict()
            lot = _set(db, lot, average_price=str(reported), stop_price=f"{stop:f}", exit_state=json.dumps(data))
        left = live.lot_left(db, lot)
        if left <= 0 and entry["state"] in live.FINAL:
            _close_lot(db, run, lot, orders, lot["exit_reason"] or "stop_loss", now)
            return None, orders, True
        if left != lot["remaining"]:
            lot = _set(db, lot, remaining=left)
        if not complete:
            return lot, orders, False
        if problem := _lost(db, run, lot, orders, facts, now):
            _set(db, lot, "lost_track", problem, state="lost_track", note=problem)
            return None, orders, False
        _watch_loss(db, run, lot, facts, now, day)
        return _set(db, lot, checked_at=stamp(facts.begun)), orders, shares == lot["remaining"]


def _watch_loss(db, run, lot, facts, now, day):
    """The loss limit counts the open lot too. It ends the buying of the day and sells nothing."""
    row = next((row for row in facts.positions if row.symbol == lot["symbol"]), None)
    if day["stopped"] or not row or not row.market_value or not row.long_quantity or not lot["average_price"] or not facts.balances or not facts.balances.equity:
        return
    result = (row.market_value / row.long_quantity - Decimal(lot["average_price"])) * lot["remaining"]
    if _loss_reached(json.loads(run["settings"]), Decimal(day["realized"]) + result, facts.balances.equity):
        _stop_day(db, run, now, "The loss limit of the run is reached for today.")


def _judge(path, run, lot):
    """(what the exit rules say now, the lot). Saves how far they have looked."""
    now, data = _now(), json.loads(lot["exit_state"])
    with _reading(path) as db:
        saved = db.execute("SELECT record FROM live_automation_signals WHERE run=? AND symbol=?", (run["id"], lot["symbol"])).fetchone()
        trade, bars = bar_reads.new_bars(db, lot["symbol"], now, _time(lot["opened_at"]), lot["last_bar"])
    record = json.loads(saved["record"]) if saved else None
    flipped, regime = signal_core.entry_signal(record, lot["strategy"], json.loads(lot["params"]),
                                               interval=lot["interval"], entry_candle=lot["candle"])
    step = signal_core.exit_step(
        state=dict(data["state"], remaining_quantity=float(lot["remaining"])), profile=json.loads(lot["exit_profile"]),
        interval=lot["interval"], bars=bars, trade=trade, now=now, opened=_time(lot["opened_at"]), last_bar=lot["last_bar"],
        session_close=lambda moment: signal_core.session_flatten_time(moment, FLATTEN),
        event=_event(now, lot["symbol"]) or "none", signal_flipped=flipped, regime_ok=regime, atr=data["atr"],
        signal_at=signal_core.exit_signal_time(record, lot["interval"]),
        cost_allowance=2 * signal_core.SIZING_DEFAULTS["stock_slippage"])
    data["state"] = step.state.to_dict()
    if step.signal_exit_at:
        data["exit_signal_time"] = step.signal_exit_at.isoformat()
    if step.last_bar != lot["last_bar"] or json.dumps(data) != lot["exit_state"]:
        with transaction(path) as db:
            lot = _set(db, lot, exit_state=json.dumps(data), last_bar=step.last_bar)
    return step.decision, lot


# ------------------------------------------------------------------------------- the engine

@dataclass
class Memory:
    """What the engine remembers of a lot between two passes. A restart forgets it, and the lot is matched again first."""
    read_at: float = float("-inf")
    entry_cancel_at: float = float("-inf")
    facts: object = None                # the last read
    matched: bool = False               # once
    fits: bool = False                  # by the read of this pass
    below: datetime | None = None
    retry_at: datetime | None = None
    doubt: tuple | None = None          # (why the last read lets nothing be sold, since when)
    unsold: str | None = None           # why the sale that is due was refused


_memories = {}          # database -> what the engine of this process remembers, by lot


def _hindered(path, lot):
    """Why the engine could not sell this lot right now, apart from the locks: (a doubt about the reads, whether it lasts, the
    refusal of a sale that is due)."""
    memory = _memories.get(str(path), {}).get(lot["id"]) if lot else None
    if memory is None:
        return None, False, None
    why, since = memory.doubt or (None, 0)
    return why, bool(why) and monotonic() - since > UNPROTECTED.total_seconds(), memory.unsold


class Engine:
    def __init__(self, path):
        self.path, self.memory, self.pruned = path, {}, None
        self.next_loss_read = float("-inf")
        _memories[str(path)] = self.memory

    async def run(self):
        while True:
            try:
                await self.step()
            except Exception:
                log.exception("A pass of the live automation engine failed.")
            await asyncio.sleep(PASS_SECONDS)

    async def _db(self, work, *args):
        """In a thread, on a transaction of its own."""
        def run():
            with transaction(self.path) as db:
                return work(db, *args)
        return await asyncio.to_thread(run)

    async def _look(self, work, *args):
        def run():
            with _reading(self.path) as db:
                return work(db, *args)
        return await asyncio.to_thread(run)

    async def step(self):
        def look(db):
            return _work(db), live.kill_reason(db), db.execute(f"SELECT 1 FROM live_automation_lots WHERE {live.UNFINISHED_LOT}").fetchone()
        runs, killed, held = await self._look(look)
        trading = held or any(run["mode"] == "armed" and _now() < _time(run["armed_until"]) for run in runs)
        unlocked = live.execution_unlocked()
        schwab.get_client().limiter.kept = schwab.RATE_RESERVE if trading or unlocked else 0
        if killed and any(run["mode"] == "armed" for run in runs):
            await self._db(_end_armings)
        if (runs or unlocked) and await asyncio.to_thread(live.take_lease, self.path):
            await asyncio.gather(*(self._one(run) for run in runs))
            if unlocked and monotonic() >= self.next_loss_read:
                self.next_loss_read = monotonic() + MANUAL_LOSS_READ_SECONDS
                await live.watch_daily_loss(self.path)
            if runs and self.pruned != (today := _day(_now())):
                await self._db(_prune)
                self.pruned = today

    async def _one(self, run):
        """The lot first. A failure of one part never stops the other, or another run."""
        for part in (self._tend, self._end_buy, self._candles):
            try:
                await part(run)
            except HTTPException as error:      # not connected, for example: the status page says it
                log.info("Live automation waits: %s", error.detail)
            except Exception as error:
                log.exception("Live automation: %s failed.", part.__name__)
                if lot := await self._look(_lot_in, run):
                    await self._say(lot, _failure(error))

    # ----- entries

    async def _candles(self, run):
        due = await self._look(_due, run, _now())
        if due and run["mode"] == "armed":
            run = await self._db(_still_armed, run)
        for symbol, interval, start, end in due:
            if job := await asyncio.to_thread(_decide, self.path, run, symbol, interval, start, end):
                try:
                    await self._enter(run, job, symbol)
                except Refused as reason:
                    await self._db(lambda db: _job(db, job, outcome="refused", reason=str(reason)))
                except HTTPException as error:
                    await self._db(lambda db: _job(db, job, outcome="refused", reason=_message(error)))

    async def _enter(self, run, job, symbol):
        def refresh(db):
            row = db.execute("SELECT * FROM live_automation_runs WHERE id=?", (run["id"],)).fetchone()
            if row["state"] != "running":
                raise Refused(f"The run is {row['state']}.")
            _may_enter(db, row, symbol, _now())
            return row, live.run_account(db, row), db.execute("SELECT * FROM live_automation_jobs WHERE id=?", (job,)).fetchone()
        run, account, row = await self._look(refresh)
        facts, quote = await asyncio.gather(live.engine_read(self.path, account), _quote(symbol))

        def plan(db):
            equity, day = facts.balances and facts.balances.equity, _today(db, run, _now())
            if day["stopped"]:
                raise Refused(day["stopped"])
            if equity and _loss_reached(json.loads(run["settings"]), Decimal(day["realized"]), equity):
                raise Refused("The loss limit of the run is reached for today.")
            return _plan(db, self.path, run, row, facts, quote, _now())
        order, planned, risked = await self._look(plan)
        saved = dict(planned=json.dumps(planned), planned_risk=f"{risked:f}")
        if run["mode"] == "observe":
            result = await live.evaluate_only(self.path, account, order, facts)
            await self._db(lambda db: _job(db, job, **saved, outcome="would_order" if result["ok"] else "refused", reason=(
                f"Would buy {order['quantity']} {symbol} at {planned['limit']} with a stop at {planned['stop']}." if result["ok"]
                else " ".join(result["failed"]))))
            return
        await self._db(lambda db: _job(db, job, **saved))
        await self._submit(run, "entry", None, order, job)

    async def _submit(self, run, purpose, lot, order, job=None, *, allow_position_lag=False):
        """Renews the lease first: the reads before an order can take longer than it lasts."""
        if not await asyncio.to_thread(live.take_lease, self.path):
            raise HTTPException(409, "Another copy of Bullward runs live automation.")
        try:
            return await live.submit_for_run(self.path, run["id"], purpose, lot, order, job, evidence=evidence_of,
                                             allow_position_lag=allow_position_lag)
        finally:
            if lot:
                self.memory[lot].read_at = float("-inf")

    # ----- the lot

    async def _end_buy(self, run):
        """What is left of a buy is cancelled after a while, whatever became of its lot."""
        def read(db):
            lot = _lot_in(db, run)
            return lot, (lot and _orders(db, lot["id"])[0]), live.kill_reason(db)
        lot, entry, killed = await self._look(read)
        if entry and not _asked(entry) and entry["state"] not in live.FINAL and (
                killed or _now() - _time(entry["dispatched_at"]) >= ENTRY_WAIT):
            memory = self.memory.setdefault(lot["id"], Memory())
            now = monotonic()
            if now - memory.entry_cancel_at < CANCEL_AGAIN.total_seconds():
                return
            if entry["broker_ref"] and (lot["state"] == "lost_track" or memory.facts is None or memory.facts.orders is None):
                memory.entry_cancel_at = now
                account = await self._look(live.run_account, run)
                memory.facts = await live.engine_read(self.path, account)
                if live.entry_cancel_addressable(entry, memory.facts):
                    if await live.cancel_for_run(self.path, run["id"], entry["id"], entry_facts=memory.facts):
                        memory.read_at = float("-inf")
                return
            if live.entry_cancel_addressable(entry, memory.facts):
                memory.entry_cancel_at = now
                if await live.cancel_for_run(self.path, run["id"], entry["id"], entry_facts=memory.facts):
                    memory.read_at = float("-inf")

    async def _tend(self, run):
        def read(db):
            lot = _lot_in(db, run)
            return (lot, _orders(db, lot["id"]), live.lot_left(db, lot)) if lot else (None, [], 0)
        lot, orders, left = await self._look(read)
        if lot is None or lot["state"] == "lost_track":
            return
        memory = self.memory.setdefault(lot["id"], Memory())
        # Another read, like the owner's page, can have recorded a sale: then the lot is brought up to date first.
        fresh, memory.fits = monotonic() - memory.read_at >= READ_SECONDS or left != lot["remaining"], False
        if fresh:
            account = await self._look(live.run_account, run)
            memory.facts = await live.engine_read(self.path, account)
            memory.read_at = monotonic()
            why = live.unsellable(memory.facts, lot["symbol"])
            memory.doubt = why and (why, memory.doubt[1] if memory.doubt else memory.read_at)
            lot, orders, memory.fits = await asyncio.to_thread(_follow, self.path, run, memory.facts)
            memory.matched |= memory.fits
        if lot is None or not lot["remaining"]:
            return
        now = _now()
        if not memory.matched:
            if lot["state"] in ("opening", "open") and await self._look(live.protection_fill, lot, memory.facts, now):
                return await self._protect(run, lot, orders, memory, allow_position_lag=True)
            return await self._say(lot, "Waiting for a complete read from Schwab that matches this position.")
        bounds = session_bounds(_day(now))
        trading = bool(bounds) and bounds[0] <= now < bounds[1]
        if trading and now >= bounds[1] - LAST_CALL and not _alive(orders, "exit"):
            await self._protect(run, lot, orders, memory)
            orders = await self._look(_orders, lot["id"])
            if not any(row["purpose"] == "protect" and row["state"] not in live.FINAL and _unanswered(row) for row in orders):
                await self._give_up(lot)
            return
        if lot["state"] in ("opening", "open"):
            await self._protect(run, lot, orders, memory)
            orders = await self._look(_orders, lot["id"])
            lot = await self._look(_lot_in, run)
            if lot is None:
                return
        if trading and lot["state"] in ("opening", "open"):
            lot = await self._watch(run, lot, orders, memory, now, bounds[1] - FLATTEN)
        if trading and lot["state"] == "closing":
            await self._leave(run, lot, orders, memory)

    async def _say(self, lot, note):
        """What the owner reads about the lot, or None when there is nothing to say any more."""
        if lot["note"] != note:
            await self._db(lambda db: _set(db, lot, note=note))

    async def _watch(self, run, lot, orders, memory, now, flatten):
        """Ask the exit rules. Returns the lot, ``closing`` when it is to be sold now. When they fail, the time still counts."""
        try:
            decision, lot = await asyncio.to_thread(_judge, self.path, run, lot)
        except Exception as error:
            log.exception("Live automation: the exit rules failed.")
            if now < flatten:
                await self._say(lot, _failure(error))
                return lot
            decision = risk.ExitDecision("exit", "session_flatten", None, None, None)
        if decision is None or decision.action != "exit":
            memory.below = memory.unsold = None
            if _covered(lot, orders):
                await self._say(lot, None)
            return lot
        stop, bid = _alive(orders, "protect"), _bid(await _quote(lot["symbol"]), _now())
        if decision.reason == "stop_loss" and _covered(lot, orders):
            # Schwab's own stop sells here. Software acts only when it does not.
            memory.below = (memory.below or now) if bid is not None and bid < Decimal(lot["stop_price"]) else None
            if memory.below is None or now - memory.below < STOP_MISSED:
                return lot
        if memory.retry_at and now < memory.retry_at:
            return lot
        memory.unsold = problem = await self._cannot_sell(run, lot, memory, bid)
        if problem:
            await self._say(lot, f"This position should be sold now ({_reason(decision.reason)}), but it cannot be. {problem}"
                                 f"{' The stop is not touched.' if stop else ''}")
            return lot
        state = json.loads(lot["exit_state"])
        state["tried"] = sum(row["purpose"] == "exit" for row in orders)
        return await self._db(lambda db: _set(db, lot, "closing", _reason(decision.reason), state="closing", exit_reason=decision.reason,
                                              exit_state=json.dumps(state), note=None))

    async def _cannot_sell(self, run, lot, memory, bid, *, selling=True):
        """Checked before the stop is taken away: a sale that cannot follow must not cost the protection. ``selling`` False: a
        stop for more shares follows, which a kill does not forbid."""
        def look(db):
            account = live.run_account(db, run)
            closed = [lock["detail"] for lock in live.run_locks(self.path, db, account, run, None, entry=False, selling=selling)
                      if not lock["open"]]
            return f"Live orders are locked: {' '.join(closed)}" if closed else live.sale_problem(db, account, lot, memory.facts)
        return await self._look(look) or (None if bid is not None else "There is no fresh quote: the ticker may be halted.")

    async def _leave(self, run, lot, orders, memory):
        """Cancel the stop, wait until that is final, then sell what is left at the market. The stop is only taken away in a
        moment in which the sale could be sent."""
        stops = [row for row in orders if row["purpose"] == "protect" and row["state"] not in live.FINAL]
        sale = _alive(orders, "exit")
        if any(order["state"] == "unknown" for order in stops + ([sale] if sale else [])):
            return await self._say(lot, "Schwab's answer to a sell order was lost. Nothing else is sold until it is resolved.")
        if sale and await self._look(live.halted_sale_reason):
            return await self._cancel(run, sale)
        if sale:
            return
        if stops:
            stop = next((row for row in stops if row["state"] in RESTING and not _asked(row)), None)
            if not stop:
                return
            if problem := await self._cannot_sell(run, lot, memory, _bid(await _quote(lot["symbol"]), _now())):
                return await self._refused(run, lot, orders, memory, problem)
            try:
                return await self._cancel(run, stop)
            except HTTPException as error:
                return await self._refused(run, lot, orders, memory, _message(error))
        if sum(row["purpose"] == "exit" for row in orders) > json.loads(lot["exit_state"])["tried"]:
            return await self._refused(run, lot, orders, memory, "The sale ended without selling everything.")
        if problem := await self._cannot_sell(run, lot, memory, _bid(await _quote(lot["symbol"]), _now())):
            return await self._refused(run, lot, orders, memory, problem)
        order = live.ticket("sell", lot["symbol"], lot["remaining"], "market", None, None, "day", "normal", None)
        try:
            sent = await self._submit(run, "exit", lot["id"], order)
        except HTTPException as error:
            return await self._refused(run, lot, orders, memory, _message(error))
        if sent["state"] == "rejected":
            await self._refused(run, lot, orders, memory, "Schwab refused the sale.")

    async def _refused(self, run, lot, orders, memory, why):
        """The position could not be sold: its stop goes back at once, and the exit is tried again a little later."""
        memory.retry_at, memory.unsold = _now() + RETRY, why
        killed = await self._look(live.halted_sale_reason)
        note = f"{killed} This position is not sold." if killed else f"The sale was refused and is tried again. {why}"
        lot = await self._db(lambda db: _set(db, lot, "open", why, state="open", exit_reason=None, note=note))
        await self._protect(run, lot, orders, memory)

    async def _protect(self, run, lot, orders, memory, *, allow_position_lag=False):
        """Protect the newly filled shares without cancelling working protection for earlier fills."""
        stops = [order for order in orders if order["purpose"] == "protect"]
        reserved = sum(live.left_to_fill(order) for order in stops if order["state"] not in live.FINAL)
        quantity = lot["remaining"] - reserved
        retry = json.loads(lot["exit_state"]).get("protection_retry") or {}
        if _covered(lot, orders) and retry:
            await self._db(_save_protection_retry, lot, None)
        if quantity <= 0 or _alive(orders, "exit"):
            return
        last = stops[-1] if stops else None
        if last and last["state"] == "rejected" and last["id"] != retry.get("intent") and last["last"] != live.MISSING_EXIT_REASON:
            await self._protection_refused(lot, retry, last["last"] or "Schwab refused the stop.", last["id"])
            return
        if retry.get("next_at") and _now() < _time(retry["next_at"]):
            return
        if reserved and not memory.fits:
            return  # Keep the first stop while the position read catches up with the additional entry fill.
        order = live.ticket("sell", lot["symbol"], quantity, "stop", None, Decimal(lot["stop_price"]), "gtc", "normal", None)
        try:
            sent = await self._submit(run, "protect", lot["id"], order, allow_position_lag=allow_position_lag)
        except HTTPException as error:
            away = live.taken_away(orders)
            restore = min(quantity, live.left_to_fill(away)) if away else 0
            if not 0 < restore < quantity:
                await self._protection_refused(lot, retry, _message(error), retry.get("intent"))
                return
            try:
                restored = live.ticket("sell", lot["symbol"], restore, "stop", None, Decimal(lot["stop_price"]), "gtc", "normal", None)
                sent = await self._submit(run, "protect", lot["id"], restored)
            except HTTPException as restore_error:
                await self._protection_refused(lot, retry, _message(restore_error), retry.get("intent"))
                return
        if sent["state"] == "rejected":
            await self._protection_refused(lot, retry, "Schwab refused the stop.", sent["id"])

    async def _protection_refused(self, lot, previous, reason, intent):
        count = previous.get("failures", 0) + 1
        delay = PROTECT_RETRY_SECONDS[min(count - 1, len(PROTECT_RETRY_SECONDS) - 1)]
        info = dict(failures=count, next_at=stamp(_now() + timedelta(seconds=delay)), intent=intent, reason=reason[:300])
        await self._db(_save_protection_retry, lot, info)

    async def _cancel(self, run, order, *, selling=True):
        """Ask once, and again when nothing came of it. The next reads say what happened."""
        if (order["state"] in RESTING or order["purpose"] == "entry" and order["state"] == "unknown") and not _asked(order):
            if await live.cancel_for_run(self.path, run["id"], order["id"], selling=selling):
                for memory in self.memory.values():
                    memory.read_at = float("-inf")

    async def _give_up(self, lot):
        """Two minutes before the close and still not sold: the owner has it, and a warning says so."""
        def give(db):
            why = ("it was not sold before the close, and the kill switch is on" if live.halted_sale_reason(db)
                   else "automation could not sell it before the close")
            text = f"{lot['symbol']} is yours now: {why}. {live.hand_over_note(db, lot)}"
            _set(db, lot, "handed_over", text, state="handed_over", closed_at=stamp(_now()), note=text, left_behind=text, exit_reason="not_sold")
        await self._db(give)


REASONS = dict(stop_loss="the stop", trailing_stop="the trailing stop", break_even_stop="the break-even stop", take_profit="the target",
               signal_reversal="the strategy turned", regime_exit="the trend ended", event_flatten="an event of the calendar",
               event_tighten="the tighter stop before an event", max_hold="the longest holding time",
               session_flatten="the end of the session", not_filled="nothing was bought", not_sold="not sold before the close",
               taken_over="you took it over")


def _reason(code):
    return REASONS.get(code, str(code).replace("_", " "))


def _failure(error):
    return (f"An error in Bullward ({type(error).__name__}) keeps automation from looking after this position right now. Watch it yourself "
            "until this message is gone.")


def _message(error):
    return error.detail["message"] if isinstance(error.detail, dict) else str(error.detail)


# ------------------------------------------------------------------------------- the page

OPENS = dict(
    code="A code change that you approve.", setting="Set BULLWARD_LIVE_EXECUTION=1 in the .env file.",
    account="Set the limits of the account and activate it on LIVE Accounts.",
    kill="Release the kill switch at the top of LIVE Accounts.", rearm="Re-arm the account at the top of LIVE Accounts.",
    recovery="Wait for Bullward to retry, then check its logs if the lock stays closed.", automation_code="A code change that you approve.",
    automation_setting="Set BULLWARD_LIVE_AUTOMATION=1 in the .env file.", lease="Keep exactly one copy of Bullward running.",
    run="Resume the run, take over a position it lost track of, or resolve an unknown order on LIVE Accounts.",
    arming="Arm the run for this session on Live Automation.")
PURPOSES = dict(entry="Buy", protect="Stop at Schwab", exit="Sale")


def _ticker(item, found):
    numbers = found.get("numbers")
    return dict(item, qualifies=found["qualified"], reason=found.get("reason"), strategy=found.get("label") if found["qualified"] else None,
                evidence_id=found.get("evidence_id"), numbers=numbers)


JOB = ("id", "symbol", "interval", "candle", "ended_at", "mode", "decision", "strategy", "evidence", "outcome", "reason", "planned_risk")


def _job_view(row):
    planned = json.loads(row["planned"]) if row["planned"] else None
    return dict({name: row[name] for name in JOB}, order=planned and {name: planned[name] for name in ("quantity", "limit", "stop")})


def _lot_view(db, lot, orders):
    """``last_known`` marks orders that the engine does not follow, or could not read for a while: what is said of them can be old."""
    exit_state, followed = json.loads(lot["exit_state"]), lot["state"] not in ("lost_track", "handed_over")
    state = exit_state["state"]
    held, recent = lot["remaining"] > 0, live.read_lately(lot)
    return dict({name: lot[name] for name in ("id", "symbol", "interval", "strategy", "state", "ordered", "bought", "remaining",
                                              "average_price", "stop_price", "note", "session", "opened_at", "closed_at", "realized",
                                              "checked_at")},
                protected=lot["state"] in ("opening", "open", "closing") and held and recent and live.engine_running(db)
                and _covered(lot, orders), can_still_fill=live.can_still_fill(lot, orders),
                protection_retry=exit_state.get("protection_retry"), kill_mode=live.kill_mode(db),
                software_stop=f"{state['stop']:.2f}" if held else None, halted=live.halted_sale_reason(db) is not None,
                target=state["target"] and f"{state['target']:.2f}",
                exit_reason=lot["exit_reason"] and _reason(lot["exit_reason"]), hand_over_text=live.hand_over_text(lot),
                hand_over_note=None if lot["state"] == "closed" else live.hand_over_note(db, lot),
                orders=[dict(intent=row["id"], purpose=PURPOSES[row["purpose"]], state=row["state"], quantity=row["quantity"],
                             order_type=row["order_type"], price=row["limit_price"] or row["stop_price"], filled=row["filled_quantity"],
                             average_price=row["average_price"], sent_at=row["dispatched_at"], last=row["last"],
                             cancelling=bool(row["cancel_requested_at"]),
                             last_known=not followed or lot["state"] != "closed" and not recent) for row in orders])


def _next_session(now):
    """(open, close) of the first session that has not ended."""
    return next(bounds for ahead in range(15) if (bounds := session_bounds(_day(now) + timedelta(days=ahead))) and now < bounds[1])


def _opens_after(moment):
    bounds = _next_session(moment)
    return bounds[0] if moment < bounds[0] else _next_session(bounds[1])[0]


def _what(lot):
    """The lot in words: what it holds, what it wants to buy, or the ticker alone once all is sold."""
    number = lot["ordered"] if lot["state"] == "opening" and not lot["bought"] else lot["remaining"]
    return f"{number} {lot['symbol']}" if number else lot["symbol"]


def _alerts(run, lot, orders, left_behind, never_settled, exit_locks, hindered, engine, day, ends, now, stale_quote=False):
    """What the owner has to know or do, the worst first."""
    found = []

    def alert(level, text, action=None):
        found.append(dict(level=level, text=text, action=action))
    for row in left_behind:
        alert("danger", row["left_behind"], "Check the position and its orders at Schwab, then confirm on Live Automation to end this message.")
    for row in never_settled:
        alert("danger", f"The buy of {row['quantity']} {row['symbol']} never got a final answer from Schwab. More shares can still arrive, and "
                        "nothing protects or sells them.", "Look at Schwab, then resolve the order on LIVE Accounts.")
    if lot:
        what, killed = _what(lot), next((lock["detail"] for lock in exit_locks if lock["id"] == "kill" and not lock["open"]), None)
        unknown = next((row for row in orders if row["state"] == "unknown"), None)
        entry = orders[0]
        if lot["state"] == "lost_track":
            stop = _alive(orders, "protect")
            rests = stop and (f"Automation's stop for {live.left_to_fill(stop)} {lot['symbol']} may still be open at Schwab. Cancel it there "
                              "if you hold fewer.")
            alert("danger", " ".join(filter(None, (f"Automation lost track of {lot['symbol']} and sends nothing more for it.",
                                                   lot["note"], rests))),
                  "Look at the position at Schwab, then take the position over.")
        else:
            if not engine:
                alert("danger", f"Live automation is not running. Only a stop at Schwab looks after {what}.", "Start Bullward.")
            seen = _time(lot["checked_at"] or lot["created_at"])
            if now - seen > UNPROTECTED:
                alert("danger", f"Schwab could not be read since {_et(seen)}. Check your {lot['symbol']} "
                                f"{'stop' if _alive(orders, 'protect') else 'position'} there.", "Look at Schwab yourself until this message is gone.")
        if unknown:
            alert("danger", f"Schwab's answer to an order was lost: {PURPOSES[unknown['purpose']].lower()}, {unknown['quantity']} "
                            f"{lot['symbol']}. " + ("More shares can still arrive before the buy is final." if unknown["purpose"] == "entry"
                                                   else "No other sell is sent for this quantity while the outcome is unknown."),
                  "Resolve the order on LIVE Accounts.")
        if lot["bought"] and not lot["remaining"] and entry["state"] not in live.FINAL and entry["state"] != "unknown":
            alert("danger", f"The entry order for {lot['symbol']} still needs a final answer from Schwab.",
                  "Check whether the buy is still open at Schwab.")
        if stale_quote:
            alert("danger", f"The latest stored quote for {lot['symbol']} is stale. Bullward cannot evaluate its software stop "
                            "against a current price.", "Check the price and any working stop at Schwab.")
        late = now - _time(entry["dispatched_at"]) > UNPROTECTED
        if lot["state"] == "opening" and not lot["bought"] and late and (_filled(entry) or lot["note"]):
            alert("danger", f"Not protected at Schwab: the buy of {lot['ordered']} {lot['symbol']} has not ended clearly, and what it "
                            "bought has no stop there or here.", "Look at the position and the order at Schwab, then take the position over.")
        data = json.loads(lot["exit_state"])
        retry = data.get("protection_retry") or {}
        first_fill = _time(data.get("first_fill_seen_at") or lot["opened_at"] or lot["created_at"])
        if (lot["state"] in ("opening", "open", "closing") and lot["remaining"] and not _covered(lot, orders)
                and (now - first_fill >= NEW_FILL_UNPROTECTED or retry)):
            stop = _alive(orders, "protect")
            uncertain_stop = any(row["purpose"] == "protect" and row["state"] == "unknown" for row in orders)
            software = ("cannot sell while the protective sell's outcome is unknown" if uncertain_stop
                        else "does not act under a kill" if killed else "acts only while Bullward runs")
            alert("danger", f"Not protected at Schwab: {what} has no working stop for all of it there"
                            f"{', or its stop is being cancelled' if stop and stop['cancel_requested_at'] else ''}. The software stop at "
                            f"${lot['stop_price']} {software}.",
                  "Place a stop at Schwab after you take the position over, or sell it.")
            if retry.get("failures", 0) >= PROTECT_ESCALATE_AFTER:
                alert("danger", f"Protection for {what} failed {retry['failures']} times. {retry['reason']} "
                                f"The next attempt is due at {_et(_time(retry['next_at']))}.",
                      "Check the position and its stops at Schwab.")
        closed = [lock["detail"] for lock in exit_locks if not lock["open"] and lock["id"] not in ("lease", "kill")]
        awaiting_buy = lot["state"] == "opening" and not lot["bought"]
        if closed and lot["state"] != "lost_track" and (lot["remaining"] or awaiting_buy):
            alert("danger", f"Automation cannot sell {what}: {' '.join(closed)}", "Change what is named here, or take the position over.")
        if killed and lot["state"] != "lost_track" and (lot["remaining"] or awaiting_buy):
            alert("danger", f"{killed} Automation does not sell {what} by its rules, also not before the close.",
                  "Sell it yourself, or release the switch on LIVE Accounts.")
        why, lasts, _ = hindered
        if why and not closed and not killed and lot["state"] != "lost_track" and lot["remaining"] and live.read_lately(lot) and (
                lasts or why not in (lot["note"] or "")):       # what cannot be read for longer has its own alert above
            alert("danger" if lasts else "warning", f"Automation cannot sell {what}: {why}",
                  "Correct what is named here, or take the position over." if lasts else None)
        if lot["state"] != "lost_track" and lot["note"]:
            alert("warning", lot["note"])
    if run["state"] == "paused":
        alert("info", f"No new buys: the run is paused. {run['reason'] or ''}".strip(), "Resume it for new buys.")
    if day["stopped"]:
        alert("warning", f"No more buys today. {day['stopped']}")
    if run["state"] != "stopped" or lot:
        flatten = _next_session(now)[1] - FLATTEN
        after = _next_session(flatten + FLATTEN)[1] - FLATTEN
        if ends is None or ends < flatten + SIGN_IN_MARGIN:
            alert("danger" if lot else "warning", "The Schwab sign-in ends before the end of the session. Without it nothing can be sold "
                                                  "by automation.", "Connect Schwab again.")
        elif ends < after + SIGN_IN_MARGIN:
            alert("warning", "The Schwab sign-in ends before the end of the next session.", "Connect Schwab again today.")
    return found


def _sentence(run, armed, lot, orders, can_sell):
    if lot:
        what = _what(lot)
        if lot["state"] == "lost_track":
            return f"Lost track of {what}. Take the position over."
        if (lot["state"] != "opening" or lot["bought"]) and not lot["remaining"]:
            more = live.can_still_fill(lot, orders)
            return (f"{'' if armed else 'No new buys. '}Sold all of its {lot['symbol']}. "
                    + (f"Its buy still rests at Schwab and can bring {more} more." if more else "The position is being finished."))
        if armed and can_sell:
            return {"opening": f"Buying {what}.", "open": f"Managing {what}.", "closing": f"Selling {what}."}[lot["state"]]
        return f"{'' if armed else 'No new buys. '}Still manages {what} {'and can sell it' if can_sell else 'but cannot sell it now'}."
    if run["state"] != "running":
        return f"{run['state'].capitalize()}. Decides nothing and sends no orders."
    return f"Armed until {_et(_time(run['armed_until']))}. Sends orders." if armed else "Observing. Sends no orders."


def _shown(path, profile, run):
    with _reading(path) as db:
        return _run_view(path, db, _run(db, profile, run))


def _exit_locks(path, db, run):
    """(the locks of protection and sales, the account or None when it is not connected)"""
    try:
        account = live.run_account(db, run)
        return live.run_locks(path, db, account, run, None, entry=False), account
    except HTTPException as error:
        return [dict(id="account", name="Account connection", open=False, detail=error.detail)], None


def _alarms(path, db, run, now):
    """The alerts of a run, without a look at its evidence."""
    lot, exit_locks = _lot_in(db, run), _exit_locks(path, db, run)[0]
    left_behind, never_settled = ([row for row in rows if row["run"] == run["id"]] for rows in (_left_behind(db, now), live.never_settled(db)))
    bounds = session_bounds(_day(now))
    stale = False
    if lot and lot["remaining"] and bounds and bounds[0] <= now < bounds[1]:
        observed = db.execute("""SELECT source_time_ms FROM observations WHERE source=? AND ticker=?
                                 ORDER BY source_time_ms DESC, id DESC LIMIT 1""", (SOURCE, lot["symbol"])).fetchone()
        seen = observed[0] if observed else _time(lot["opened_at"] or lot["created_at"]).timestamp() * 1000
        stale = now.timestamp() * 1000 - seen > bar_reads.EXIT_QUOTE_MAX_AGE_MS
    return _alerts(run, lot, _orders(db, lot["id"]) if lot else [], left_behind, never_settled, exit_locks, _hindered(path, lot),
                   live.engine_running(db), _today(db, run, now), _sign_in_ends(), now, stale)


def _let_go(db, now):
    """The runs with a warning about a position that automation does not manage any more."""
    return {row["run"] for row in _left_behind(db, now) + live.never_settled(db)}


def dangers(path, profile):
    """What needs the owner now, for the bar of every LIVE page. It never raises: the switches of that page have to work."""
    try:
        now = _now()
        with _reading(path) as db:
            names = dict(db.execute("SELECT id, name FROM live_accounts WHERE profile=?", (profile,)).fetchall())
            return [dict(account=run["account"], name=names[run["account"]], text=alert["text"], action=alert["action"])
                    for run in _work(db, *_let_go(db, now)) if run["profile"] == profile
                    for alert in _alarms(path, db, run, now) if alert["level"] == "danger"]
    except Exception:
        log.exception("The alerts of live automation could not be read.")
        return [dict(account=None, name="Live Automation", text="The state of live automation could not be read.",
                     action="Look at Live Automation, and at your positions at Schwab.")]


def _run_view(path, db, run):
    now, lot = _now(), _lot_in(db, run)
    orders, day, found = _orders(db, lot["id"]) if lot else [], _today(db, run, now), _found(db, run, now)
    account = db.execute("SELECT * FROM live_accounts WHERE id=?", (run["account"],)).fetchone()
    exit_locks, connected = _exit_locks(path, db, run)
    locks = live.run_locks(path, db, connected, run, _parts(found)) if connected else exit_locks
    problem = None if connected else exit_locks[0]["detail"]
    opened = {lock["id"]: lock["open"] for lock in locks}
    armed, config = run["mode"] == "armed" and opened.get("arming", False), json.loads(run["settings"])
    why, _, unsold = _hindered(path, lot)
    would, can_sell = _would_have(db, run, now), all(lock["open"] for lock in exit_locks) and not (why or unsold)
    last = {item["symbol"]: db.execute("""SELECT * FROM live_automation_jobs WHERE run=? AND symbol=? AND interval=?
                                          ORDER BY candle DESC LIMIT 1""", (run["id"], item["symbol"], item["interval"])).fetchone()
            for item, _ in found}
    recent = db.execute("SELECT * FROM live_automation_lots WHERE run=? AND state IN ('closed', 'handed_over') ORDER BY closed_at DESC LIMIT 10",
                        (run["id"],)).fetchall()
    events = db.execute("SELECT lot, change, cause, at FROM live_automation_events WHERE run=? ORDER BY id DESC LIMIT 20", (run["id"],))
    return dict(
        id=run["id"], account=run["account"], name=account["name"], mask=account["mask"], state=run["state"], armed=armed,
        sentence=_sentence(run, armed, lot, orders, can_sell), can_sell=can_sell, reason=run["reason"], problem=problem,
        settings=config, settings_hash=run["settings_hash"],
        limits=_limits_view(live.limits_of(db, run["account"])), armed_until=run["armed_until"] if armed else None,
        arm_text=connected and live.phrase(ARM, connected),
        can_arm=not armed and all(is_open for key, is_open in opened.items() if key != "arming"),
        locks=[dict(lock, opens=None if lock["open"] else OPENS[lock["id"]]) for lock in locks],
        tickers=[dict(_ticker(item, row), last=(job := last[item["symbol"]]) and _job_view(job)) for item, row in found],
        today=dict(entries=day["entries"], max_entries=config["max_entries"], realized=day["realized"], losing=day["losing"],
                   max_losing=config["max_losing"], stopped=day["stopped"], would_order=[_job_view(row) for row in would]),
        lot=lot and _lot_view(db, lot, orders), lots=[_lot_view(db, row, _orders(db, row["id"])) for row in recent],
        left_behind=[dict(lot=row["id"], symbol=row["symbol"], quantity=row["remaining"], text=row["left_behind"],
                          hand_over_text=live.hand_over_text(row)) for row in _left_behind(db, now) if row["run"] == run["id"]],
        alerts=_alarms(path, db, run, now),
        events=[dict(row) for row in events])


def _limits_view(limits):
    return {name: dict(label=LABELS[name], default=f"{default.normalize():f}", most=f"{most.normalize():f}")
            for name, (default, most) in _caps(limits).items()}


def status(path, profile):
    """Everything the page shows."""
    now = _now()
    opened, closed = _next_session(now)
    with _reading(path) as db:
        runs = [_run_view(path, db, row) for row in _work(db, *_let_go(db, now))
                if row["profile"] == profile]
        accounts = []
        for row in db.execute("SELECT * FROM live_accounts WHERE profile=? AND kind='broker' AND status='active' ORDER BY rowid",
                              (profile,)).fetchall():
            try:
                _account(db, profile, row["id"])
                reason = None
            except HTTPException as error:
                reason = "Live automation supports Schwab only." if row["provider"] != "schwab" else error.detail
            accounts.append(dict(id=row["id"], name=row["name"], mask=row["mask"], provider=row["provider"], supported=reason is None,
                                 reason=reason, run=next((run["id"] for run in runs if run["account"] == row["id"]
                                                          and run["state"] != "stopped"), None),
                                 limits=_limits_view(live.limits_of(db, row["id"]))))
        engine = live.engine_running(db)
    return dict(
        environment="live", as_of=stamp(now), intervals=list(INTERVALS), max_tickers=MAX_TICKERS,
        notice="Live automation buys only when a strategy passes the full evidence bar for exactly this ticker and interval. "
               "When none does, it buys nothing.",
        engine=dict(running=engine, text="Live automation is running." if engine else
                    "Live automation is not running here. It starts with the first run, unless another copy of Bullward runs it."),
        session=dict(open=stamp(opened), close=stamp(closed), buys_from=stamp(opened + ENTRY_FROM), buys_until=stamp(closed - ENTRY_UNTIL),
                     flatten_at=stamp(closed - FLATTEN), trading_now=opened <= now < closed),
        accounts=accounts, runs=runs)


JOBS_PAGE = 50


def jobs(path, profile, run, cursor=None):
    """The decisions of a run, newest first."""
    with _reading(path) as db:
        _run(db, profile, run)
        rows = db.execute("SELECT * FROM live_automation_jobs WHERE +run=? AND id<? ORDER BY id DESC LIMIT ?",
                          (run, cursor or 2**62, JOBS_PAGE)).fetchall()
    return dict(jobs=[_job_view(row) for row in rows], next=rows[-1]["id"] if len(rows) == JOBS_PAGE else None)
