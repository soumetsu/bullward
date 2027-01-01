"""Prospective, order-free Active comparisons. The only writable state is in arena_*.

One completed-history decision at the open. A later fresh NBBO can fill it
within the opening window. Between decisions we still protect every position.
The first complete session starts after launch. The exchange close is finalized
from settled daily candles, even if that work resumes the next morning.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
from time import perf_counter

from . import costs, exits, history, multi_sleeve as ms, risk, shadow_arena as arena, universe
from .timeframes import EASTERN, session_bounds

log = logging.getLogger(__name__)
VARIANTS = ("control", "A", "B", "C")
VERSION = ms.VARIANT_VERSION
POLL_SECONDS = 30
MAX_GAP = timedelta(minutes=5)
ENTRY_WINDOW = timedelta(minutes=5)
CONFIG = ms.resolve_config("aggressive")
CODE_MODULES = (
    "arena_runner", "shadow_arena", "multi_sleeve", "risk", "costs", "exits", "universe", "ticker_ranking",
    "timeframes", "backtest", "history", "schwab", "event_calendar", "news_watch", "news_store", "news",
    "corporate_actions", "corporate_action_sources", "benchmark", "tax",
)


def _code_signature():
    """Capture this process's policy at import, never re-read a deployment during a tick."""
    digest = sha256()
    for name in CODE_MODULES:
        path = Path(__file__).with_name(name + ".py")
        # A partial research checkout may omit a sibling module. Installing
        # it later must not let the two builds share a frozen signature.
        digest.update(name.encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest() if path.exists() else b"missing")
    return digest.hexdigest()


CODE_SIGNATURE = _code_signature()


def _runs():
    return [(arena.CHAMPION if key == "control" else arena.CHALLENGER, key,
             dict(arena.BASE_CONFIG, kind="comparison", variant=key, version=VERSION,
                  risk_level=CONFIG.risk_level, execution_delay_steps=1))
            for key in VARIANTS]


def _signature(symbols, cash):
    payload = [VERSION, CODE_SIGNATURE, symbols, cash, _runs(), asdict(CONFIG), risk.RISK_PCT[CONFIG.risk_level],
               POLL_SECONDS, ENTRY_WINDOW.total_seconds(), MAX_GAP.total_seconds()]
    return sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def start_comparison(db_path, profile_id, symbols, initial_cash=25_000):
    """Create once per profile and policy while running. Caller authenticates the profile."""
    symbols = tuple(symbols)
    if len(symbols) != 37 or set(symbols) != set(universe.CURATED_SYMBOLS):
        raise arena.ArenaError("The frozen comparison requires all 37 curated symbols.")
    symbols = universe.CURATED_SYMBOLS
    cash = arena._finite(initial_cash, "initial_cash", minimum=100)
    if cash > 100_000_000:
        raise arena.ArenaError("Initial balance exceeds the research limit.")
    signature = _signature(symbols, cash)
    owner = str(profile_id)
    with arena.transaction(db_path) as db:
        if not db.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (owner,)).fetchone():
            raise arena.NotFound("Profile not found.")
        existing = db.execute("""SELECT c.* FROM arena_comparisons c JOIN arena_experiments e
            ON e.id=c.experiment_id WHERE e.status='running' AND e.profile_id=?""", (owner,)).fetchone()
        if existing:
            if existing["signature"] != signature:
                raise arena.ArenaError("A different frozen comparison is already running for this profile.")
            return existing["experiment_id"]
        started = arena.stamp(datetime.now(UTC))
        experiment = arena._create(db, owner, "Active Multi-Sleeve vs SPY", _runs(), cash, started)
        db.execute("""INSERT INTO arena_comparisons(experiment_id, signature, version, symbols_json, health, progress_json)
                      VALUES(?,?,?,?, 'waiting',?)""", (experiment, signature, VERSION, arena._json(symbols),
                                                       arena._json({"code_signature": CODE_SIGNATURE})))
    return experiment


def _row(db, experiment_id):
    row = db.execute("""SELECT c.*, e.status, e.started_at, e.profile_id FROM arena_comparisons c
                        JOIN arena_experiments e ON e.id=c.experiment_id WHERE e.id=?""", (experiment_id,)).fetchone()
    if not row:
        raise arena.NotFound("Frozen comparison not found.")
    return row


# Outages of this workstation: no prices, no news or no opening step for longer than MAX_GAP. A few of them are allowed.
# Everything else (wrong corporate actions, unusable candles, changed code) means the books may be wrong, and stays final.
STOP_GAP, NEWS_GAP, OPEN_GAP = ("Stop monitoring gap for ", "No recent successful market news fetch.",
                                "Missed valid opening signal.")
POLL_GAP, END_GAP = "Incomplete intraday monitoring.", "Incomplete end-of-session monitoring."
ALLOWED_GAPS, GAP_SESSIONS = 3, 126


def only_outages(errors):
    return all(error.startswith((STOP_GAP, NEWS_GAP, OPEN_GAP, POLL_GAP, END_GAP)) for error in errors)


def _invalidate(state, errors):
    state["incomplete"] = True
    state.setdefault("failure", next(e for e in errors if not only_outages([e])))


def allowed_gaps(valid):
    """Three incomplete sessions from the start, later three for every 126 counted ones."""
    return max(ALLOWED_GAPS, valid * ALLOWED_GAPS // GAP_SESSIONS)


def open_errors(state):
    """Errors of the current session, unless it closed as one of the allowed incomplete sessions."""
    return [] if state.get("day") in state.get("gaps", {}) and only_outages(state.get("errors", [])) else state.get("errors", [])


def _health(state):
    if state.get("incomplete") or open_errors(state):
        return "incomplete"
    if state.get("last_close") != state["day"]:
        return "monitoring"
    return "verifying" if state.get("pending_actions") else "closed"


def confirmed_gaps(state):
    return {d: errors for d, errors in state.get("gaps", {}).items() if d not in state.get("pending_gaps", [])}


def _validate(row, books):
    symbols = tuple(json.loads(row["symbols_json"]))
    cash = books[0].initial_cash
    if (json.loads(row["progress_json"]).get("code_signature") != CODE_SIGNATURE or
            row["version"] != VERSION or symbols != universe.CURATED_SYMBOLS or
            row["signature"] != _signature(symbols, cash) or any(book.initial_cash != cash for book in books) or
            [(b.role, b.label, b.config) for b in books] != _runs()):
        raise arena.ArenaError("The frozen comparison signature or version changed.")


def _halt(db_path, row, at, reason):
    """Irreversible evidence break. Freeze the last intact books and keep the reason after a revert."""
    key = row["experiment_id"]
    with arena.transaction(db_path) as db:
        latest = _row(db, key)
        if latest["status"] != arena.RUNNING or latest["progress_json"] != row["progress_json"]:
            return
        state = json.loads(latest["progress_json"])
        state["incomplete"] = True
        _coverage(state, reason)
        ended = max(arena.stamp(at), latest["started_at"])
        db.execute("""UPDATE arena_comparisons SET health='blocked', checked_at=?, detail=?, progress_json=?
                      WHERE experiment_id=?""", (ended, reason, arena._json(state), key))
        db.execute("UPDATE arena_experiments SET status='stopped',ended_at=? WHERE id=?", (ended, key))
        db.execute("UPDATE arena_runs SET status='stopped' WHERE experiment_id=?", (key,))


def limitation(state):
    count = len(state.get("undated", ()))
    return f"Earnings dates missing for {count} stock(s). No earnings blackout applied to them." if count else None


def metadata(row):
    state = json.loads(row["progress_json"])
    errors = list(open_errors(state))
    errors.extend(state.get("action_errors", []))
    if state.get("pending_actions"):
        errors.append("Corporate actions await next-day verification.")
    if state.get("incomplete"):
        errors.append("An earlier session has missing evidence.")
    return {key: row[key] for key in ("experiment_id", "status", "version", "signature", "health",
                                      "checked_at", "detail")} | {
        "undated_stocks": state.get("undated", []), "limitation": limitation(state),
        "symbols": json.loads(row["symbols_json"]), "variants": list(VARIANTS), "code_signature": state.get("code_signature"),
        "session": state.get("day"), "last_close": state.get("last_close"),
        "valid_sessions": state.get("valid", 0), "coverage_errors": errors,
        "incomplete_sessions": confirmed_gaps(state), "allowed_incomplete": allowed_gaps(state.get("valid", 0)),
        "automatic_promotion": False, "preliminary_sessions": 20, "required_sessions": 126}


def status(db_path, profile_id):
    """Latest owned comparison. No account identifiers in responses."""
    with arena._reader(db_path) as db:
        row = db.execute("""SELECT c.*, e.status FROM arena_comparisons c JOIN arena_experiments e
            ON e.id=c.experiment_id WHERE e.profile_id=? ORDER BY e.created_at DESC, e.rowid DESC LIMIT 1""",
                         (str(profile_id),)).fetchone()
    return metadata(row) if row else {"status": "idle", "experiment_id": None, "automatic_promotion": False}


def _previous(day):
    for days in range(1, 15):
        candidate = day - timedelta(days=days)
        if session_bounds(candidate):
            return candidate
    raise arena.ArenaError("Exchange calendar unavailable.")


def _actions(db_path, symbols, day, owner, dividend_symbols=None):
    from .corporate_actions import load_actions
    return load_actions(db_path, symbols, day, day, profile_id=owner, price_basis="as_traded",
                        dividend_symbols=dividend_symbols)


def _opening_actions(db_path, row, day):
    books, _ = arena._load(db_path, row["experiment_id"])
    dividends = {"SPY"}.union(*(book.positions for book in books))
    return _actions(db_path, universe.CURATED_SYMBOLS, day, row["profile_id"], dividends)


def _actions_hash(events, overnight):
    # Every ranked price series depends on its split basis. Only prior
    # holders receive cash. The passive benchmark reinvests on the ex-date.
    facts = []
    for name in sorted(set(overnight) | set(universe.CURATED_SYMBOLS)):
        event = events.get(name, {})
        cash = float(event.get("cash", 0.)) if name in overnight or name == "SPY" else 0.
        facts.append((name, cash, float(event.get("split", 1.)),
                      event.get("pay_date") if name in overnight and cash else None))
    return sha256(arena._json(facts).encode()).hexdigest()


def _verify_actions(db_path, experiment, today):
    """Recheck provisional closes. A benchmark-only dividend can be corrected without touching a book."""
    with arena._reader(db_path) as db:
        row = _row(db, experiment)
        pending = db.execute("""SELECT session,actions_hash,errors_json,books_json,dividend FROM arena_session_closes
            WHERE experiment_id=? AND session<? AND action_errors_json <> '[]' ORDER BY session LIMIT 5""",
                             (experiment, str(today))).fetchall()
    for close in pending:
        day = close["session"]
        marks = json.loads(close["books_json"])
        overnight = {name for mark in marks.values() for name in mark["overnight"]}
        found = _actions(db_path, universe.CURATED_SYMBOLS, day, row["profile_id"], overnight | {"SPY"})
        if found["errors"]:
            continue
        errors = json.loads(close["errors_json"])
        was_clean = not errors
        events = found["events"].get(day, {})
        dividend = close["dividend"]
        spy = events.get("SPY", {})
        original = dict(events, SPY=dict(spy, cash=dividend)) if "SPY" not in overnight else events
        if close["actions_hash"] != _actions_hash(original, overnight):
            errors.append(f"Corporate actions changed after the {day} simulation.")
        elif dividend != spy.get("cash", 0.):
            dividend = arena._finite(spy.get("cash", 0.), "dividend", minimum=0.)
            for mark in marks.values():
                mark["spy_dividend_corrected"] = True
        with arena.transaction(db_path) as db:
            latest = _row(db, experiment)
            if latest["status"] != arena.RUNNING or not db.execute("""UPDATE arena_session_closes
                SET action_errors_json='[]', errors_json=?, dividend=?, books_json=?
                WHERE experiment_id=? AND session=? AND action_errors_json <> '[]'""",
                (arena._json(errors), dividend, arena._json(marks), experiment, day)).rowcount:
                continue
            state = json.loads(latest["progress_json"])
            state["pending_actions"] -= 1
            state["valid"] += int(not errors)
            if was_clean:
                state["pending_clean"] -= 1
            if day in state.get("pending_gaps", []):
                state["pending_gaps"].remove(day)
            if not only_outages(errors):
                _invalidate(state, errors)
                state.get("gaps", {}).pop(day, None)
            if state["day"] == day:
                state.update(action_errors=[], errors=errors)
            db.execute("UPDATE arena_comparisons SET progress_json=?, health=?, detail=? WHERE experiment_id=?",
                       (arena._json(state), _health(state), state.get("failure"), experiment))


def _apply_actions(book, day, events):
    """Apply only to overnight holdings, before stops or buys. A receivable isn't cash."""
    for symbol, position in book.positions.items():
        event = events.get(symbol, {})
        split = arena._finite(event.get("split", 1.), "split", minimum=arena._EPS)
        cash = arena._finite(event.get("cash", 0.), "cash", minimum=0.)
        if split != 1:
            shares = position["quantity"] * split
            if not math.isclose(shares, round(shares), abs_tol=1e-8):
                raise arena.ArenaError("Fractional split requires cash-in-lieu evidence.")
            position["quantity"] = round(shares)
            for field in ("entry_price", "mark", "initial_risk", "atr", "target"):
                if position[field] is not None:
                    position[field] /= split
            if state := position["state"]:
                for field in ("entry_price", "stop", "high_water", "initial_risk_per_unit"):
                    state[field] /= split
                for field in ("quantity", "remaining_quantity"):
                    state[field] *= split
            pending = book.waiting_exits.get(symbol)
            if pending and pending["quantity"] is not None:
                pending["quantity"] = round(pending["quantity"] * split)
        if cash:
            amount = cash * position["quantity"]
            pay = event.get("pay_date") or "unconfirmed"
            book.receivables[pay] = book.receivables.get(pay, 0.) + amount
            position["proceeds"] += amount
    for pay in list(book.receivables):
        if pay <= day:
            book.cash += book.receivables.pop(pay)


def _protect(book, snapshot):
    """A stop or adverse verdict takes precedence over all outstanding plans."""
    book.protect(snapshot)
    for symbol in book.positions:
        event = snapshot.events.get(symbol, {})
        if symbol in snapshot.news or event.get("trading_days_away") == 0:
            reason = "adverse_news" if symbol in snapshot.news else "event_flatten"
            book.waiting_exits[symbol] = {"quantity": None, "reason": reason}
    buys, book.waiting_entries = book.waiting_entries, []
    book.execute(snapshot)
    book.mark(snapshot)
    return buys


def _fill(book, pending, snapshot, progress, news_fresh=True):
    """Recheck the account after every execution, including gap opens and top-ups."""
    sold = {item["symbol"] for item in book.fills if item["side"] == "sell"}
    for entry in sorted(pending, key=lambda item: item["sleeve"] == "defensive"):
        symbol, sleeve = entry["symbol"], entry["sleeve"]
        if sleeve == "defensive" and any(e["sleeve"] != "defensive" for e in book.waiting_entries):
            book.waiting_entries.append(entry)
            continue
        if (symbol in sold or symbol in book.waiting_exits or symbol in snapshot.news or
                snapshot.events.get(symbol, {}).get("blocked")):
            book.skip(symbol, "protection_or_blackout")
            continue
        signal = arena._moment(progress["signal_at"])
        if snapshot.as_of - signal > ENTRY_WINDOW:
            book.skip(symbol, "expired_signal")
            continue
        if sleeve != "defensive" and not news_fresh:
            # Without a recent fetch, an empty list of adverse news proves nothing. Wait as for a quote.
            book.skip(symbol, "news_not_fresh")
            book.waiting_entries.append(entry)
            continue
        price, refused = snapshot.buy_price(symbol)
        quoted = risk.quote_time_ms(snapshot.quotes.get(symbol, {}))
        if refused or not quoted or quoted <= risk.to_ms(signal) or any(
                snapshot.sell_price(s) is None for s in book.positions):
            book.skip(symbol, refused or "awaiting_next_quote")
            book.waiting_entries.append(entry)
            continue
        if entry.get("max_price") and price > entry["max_price"]:
            book.skip(symbol, "extended_at_fill")
            continue
        described = book.describe()
        for name, position in described.items():
            position["mark"] = book.positions[name]["mark"]
        one_way = price - snapshot.price(symbol)
        room, reason = ms.entry_capacity(
            symbol, sleeve, price, entry.get("stop_distance"), variant=book.label, config=CONFIG,
            equity=book.equity - one_way * entry["quantity"], cash=book.cash, peak_equity=book.closing_peak,
            history=snapshot.bars, positions=described, macro=book.entry_state["macro"], one_way=one_way)
        if room:
            book._buy(dict(entry, quantity=min(room, entry["quantity"])), snapshot)
            book.mark(snapshot)
        else:
            book.skip(symbol, reason)


def _signal(book, snapshot, symbols):
    inputs = snapshot.inputs()
    positions = book.describe()
    for symbol, position in positions.items():
        position["mark"] = book.positions[symbol]["mark"]
        # A tightened core stop first applies at the addition. Leave the
        # actual opening time and minimum holding period in the book intact.
        if added := book.positions[symbol].get("added_at"):
            position["opened_at"] = added
    sold = {fill["symbol"] for fill in book.fills if fill["side"] == "sell"}
    symbols = sorted(set(symbols) - sold - book.waiting_exits.keys())
    plan = ms.evaluate_portfolio(**inputs, equity=book.equity, cash=book.cash, open_positions=positions,
                                 config=CONFIG, entry_symbols=symbols, variant=book.label,
                                 peak_equity=book.closing_peak, entry_state=book.entry_state)
    reply = arena._parse_reply(plan, book.positions)
    if book.label != "control":
        # Never follow an active setup more than one ATR beyond its signal close.
        planned = {entry["symbol"]: entry for entry in plan["entries"]}
        for entry in reply.entries:
            if entry["sleeve"] in ms.STOCK_SLEEVES:
                original = planned[entry["symbol"]]
                entry["max_price"] = original["entry_price"] + original["thesis"]["atr"]
    book.entry_state["macro"] = plan["macro_regime"]
    book.decide(reply, snapshot, queue_only=True)


def _coverage(progress, error):
    errors = progress.setdefault("errors", [])
    if error not in errors and len(errors) < 25:
        errors.append(error)


def _check_protection(books, snapshot, state):
    """A missed poll is tolerable, a gap in stop monitoring longer than MAX_GAP is not."""
    at = snapshot.as_of
    opened = session_bounds(at.astimezone(EASTERN).date())[0]
    last = state.setdefault("last_bid", {})
    protected = {name for book in books for name, position in book.positions.items() if position["state"]}
    for name in protected:
        previous = arena._moment(last[name]) if name in last else opened
        if at - previous > MAX_GAP:
            _coverage(state, f"{STOP_GAP}{name}.")
        if snapshot.sell_price(name) is not None:
            last[name] = arena.stamp(at)


def _check_news(state, at, opened, fresh):
    """The news worker polls near its own freshness limit. Allow the same short gap as for the stops."""
    previous = arena._moment(state["news_at"]) if state.get("news_at") else opened
    if at - previous > MAX_GAP:
        _coverage(state, NEWS_GAP)
    if fresh:
        state["news_at"] = arena.stamp(at)


def _note_undated(books, snapshot, state, judged):
    """A known FOMC or earnings blackout blocks a stock. Missing earnings dates do not, exactly as in the
    paper automations. Remember for good which stocks were judged, waiting or held without them."""
    concerned = {*judged, *(name for book in books for name in
                            (*book.positions, *(entry["symbol"] for entry in book.waiting_entries)))}
    missing = {name for name in concerned if not universe.is_etf(name) and
               snapshot.events.get(name, ms.UNAVAILABLE_EVENT).get("status") in (None, "calendar_unavailable")}
    state["undated"] = sorted(missing.union(state.get("undated", ())))


def _trading_step(books, snapshot, state, first, symbols, news_fresh):
    at = snapshot.as_of
    _note_undated(books, snapshot, state, symbols if first else ())
    previous = arena._moment(state["last"]) if state.get("last") else session_bounds(at.astimezone(EASTERN).date())[0]
    if at - previous > MAX_GAP:
        _coverage(state, POLL_GAP)
    state["last"] = arena.stamp(at)
    _check_protection(books, snapshot, state)
    if first:
        state["signal_at"] = arena.stamp(at)
    for book in books:
        start = perf_counter()
        pending = _protect(book, snapshot)
        if state.get("awaiting_basis"):
            # Stops continue while the opening decision waits. Do not rebuy
            # a stopped position when its first usable signal arrives.
            sold = {f["symbol"] for f in book.fills if f["side"] == "sell"}
            before = state.setdefault("opening_sales", {})
            before[book.label] = sorted(sold.union(before.get(book.label, [])))
        elif first:
            try:
                sold = state.get("opening_sales", {}).get(book.label, [])
                _signal(book, snapshot, [s for s in symbols if s not in sold])
            except Exception as error:
                book.evaluator_failures += 1
                book.waiting_entries = []
                book.skip("*", "evaluator_failed")
                _coverage(state, f"{book.label} evaluator failed ({type(error).__name__}).")
            book.decisions += 1
            book.evaluator_ms = (perf_counter() - start) * 1000
            book.latency_ms += book.evaluator_ms
        else:
            _fill(book, pending, snapshot, state, news_fresh)
        for fill in book.fills:
            if fill["side"] == "buy" and fill["sleeve"] != arena.DEFENSIVE:
                state["last_bid"][fill["symbol"]] = state["last"]
        if book.label != "control":
            touched = {item["symbol"] for item in book.fills if item["side"] == "sell"}
            for name in touched:
                book.entry_state.setdefault("last", {})[name] = book.entry_state.get("tick", 0)


def _first_stop_move(book, snapshot):
    """Move the stop of a position bought or added to today, as the Lab does at the same close.

    Today's candle also covers minutes before the fill. Use the highest bid since then instead.
    """
    for symbol, position in book.positions.items():
        state = position["state"]
        close = snapshot.bars[symbol][-1]["close"]
        if not state or arena.last_purchase(position) <= snapshot.starts[symbol][-1] or close <= state["stop"]:
            continue
        bar = dict(open=close, high=max(close, state["high_water"]), low=close, close=close)
        costs_both_ways = 2 * costs.fill_friction(symbol, position["entry_price"], snapshot.as_of)
        _, moved = exits.step(position["profile"], state, bar, {
            "atr": snapshot.last_atr(symbol), "cost_allowance_per_unit": costs_both_ways})
        position["state"] = moved.to_dict()


def _close(books, snapshot, state):
    day = state["day"]
    if snapshot.as_of - arena._moment(state["last"]) > MAX_GAP:
        _coverage(state, END_GAP)
    _check_news(state, snapshot.as_of, session_bounds(date.fromisoformat(day))[0], False)
    _check_protection(books, snapshot, state)
    for book in books:
        if any(not _ends_on(snapshot.bars.get(name), day) for name in book.positions):
            # Retry settlement. A previous close must never raise the current peak.
            raise arena.ArenaError("Waiting for completed closing marks for all holdings.")
        book.protect(snapshot)
        _first_stop_move(book, snapshot)
        book.mark(snapshot)
        for item in book.waiting_entries:
            book.skip(item["symbol"], "expired_signal")
        book.waiting_entries = []
        book.closing_peak = max(book.closing_peak, book.equity - book.api_spend)
    state["last_close"] = day
    pending = bool(state["action_errors"])
    state["pending_actions"] = state.get("pending_actions", 0) + int(pending)
    errors = state.get("errors", [])
    state["valid"] = state.get("valid", 0) + int(not pending and not errors)
    # A pending clean close can only become valid or invalidate the entire
    # run. Reserve its chronological place without counting it as evidence.
    state["pending_clean"] = state.get("pending_clean", 0) + int(pending and not errors)
    if errors and only_outages(errors):
        gaps = state.setdefault("gaps", {})
        gaps[day] = errors
        if pending:
            state.setdefault("pending_gaps", []).append(day)
        if len(gaps) > allowed_gaps(state["valid"] + state["pending_clean"]):
            state["incomplete"] = True
            state.setdefault("failure", f"Incomplete session allowance exceeded on {day}.")
    elif errors:
        _invalidate(state, errors)


def _ends_on(bars, day):
    return bool(bars and str(arena._bar_start(bars[-1]).astimezone(EASTERN).date()) == day)


def _splits(events, day):
    return {name: [day, arena._finite(event["split"], "split", minimum=arena._EPS)]
            for name, event in events.items() if event.get("split", 1.) != 1.}


def _basis_mid(quote, at):
    if not quote or risk.check_quote_age(quote, at, arena.LIMITS)[0]:
        return None
    bid, ask = (risk._num(quote.get(key)) for key in ("bid", "ask"))
    if not bid or not ask or not 0 < bid <= ask:
        return None
    return (bid + ask) / 2


def _basis_matches(series, split_day, factor, quote, at):
    """Check both sides of a known split, even when the newest saved bar is already adjusted."""
    mid = _basis_mid(quote, at)
    if not series or mid is None:
        return False
    # A move closer to the mechanical split than to unchanged value cannot
    # establish the basis. Bound the tolerance even for very large splits.
    tolerance = min(math.log(1.25), abs(math.log(factor)) / 2)
    if abs(math.log(mid / series[-1]["close"])) > tolerance:
        return False
    for left, right in zip(series, series[1:]):
        if str(arena._bar_start(left).date()) < split_day <= str(arena._bar_start(right).date()):
            return abs(math.log(right["open"] / left["close"])) <= tolerance
    return True


def _save(db_path, row, books, previous, state, snapshot, *, closing):
    at = arena.stamp(snapshot.as_of)
    for book in books[1:]:
        book.compare(books[0], snapshot.as_of)
    health = _health(state)
    with arena.transaction(db_path) as db:
        current = _row(db, row["experiment_id"])
        if (current["status"] != arena.RUNNING or current["signature"] != row["signature"] or
                current["progress_json"] != row["progress_json"] or
                arena._latest(db, books[0].run_id)["as_of_utc"] != previous):
            return False
        for book in books:
            arena._insert_point(db, book, at, {
                "snapshot_id": snapshot.id, "decision_ms": getattr(book, "evaluator_ms", None),
                "regime": book.entry_state.get("macro", {}).get("label"), "executed_trades": book.fills,
                "skipped_decisions": book.skips, "unpriced": book.unpriced, "session_close": closing})
        if closing:
            spy = snapshot.bars["SPY"][-1]
            marks = {b.run_id: {"equity": b.equity - b.api_spend, "api_spend": b.api_spend,
                                "overnight": state["overnight"][b.run_id], "code_signature": CODE_SIGNATURE,
                                "turnover": b.turnover, "open_stop_risk_pct": b.stop_risk} for b in books}
            db.execute("""INSERT INTO arena_session_closes
                (experiment_id, session, spy_open, spy_close, dividend, split, books_json, errors_json,
                 actions_hash, action_errors_json) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (row["experiment_id"], state["day"], spy["open"], spy["close"], state["dividend"],
                        state["split"], arena._json(marks), arena._json(state.get("errors", [])),
                        state["actions_hash"], arena._json(state["action_errors"])))
        db.execute("""UPDATE arena_comparisons SET progress_json=?, health=?, checked_at=?, detail=?
                      WHERE experiment_id=?""", (arena._json(state), health, at, state.get("failure"), row["experiment_id"]))
    return True


def advance(db_path, experiment_id, *, as_of, bars, quotes, events, news, actions=None, closing=False,
            news_fresh=None):
    """One atomic, restartable step. All reads and calculations precede the short write lock."""
    at = arena._moment(as_of)
    day = at.astimezone(EASTERN).date()
    bounds = session_bounds(day)
    if not bounds or (at != bounds[1] if closing else not bounds[0] <= at < bounds[1]):
        return False
    with arena._reader(db_path) as db:
        row = _row(db, experiment_id)
    if row["status"] != arena.RUNNING or arena._moment(row["started_at"]) > bounds[0]:
        return False
    try:
        books, previous = arena._load(db_path, experiment_id)
        _validate(row, books)
    except arena.ArenaError as error:
        _halt(db_path, row, at, str(error))
        raise
    state = json.loads(row["progress_json"])
    if arena.stamp(at) <= previous or state.get("last_close") == str(day):
        return False
    first = state.get("day") != str(day)
    if closing and (first or quotes):
        return False
    symbols = json.loads(row["symbols_json"])
    if first:
        prior = _previous(day)
        if (arena._moment(row["started_at"]) <= session_bounds(prior)[0] and
                state.get("last_close") != str(prior)):
            _halt(db_path, row, at, "Missed a complete session or its close. Books frozen before corporate actions.")
            return False
        overnight = {book.run_id: sorted(book.positions) for book in books}
        held = {s for names in overnight.values() for s in names}
        state.update(day=str(day), errors=[], last=None, last_bid={}, news_at=None, overnight=overnight)
        if actions is None:
            actions = _actions(db_path, symbols, str(day), row["profile_id"], held | {"SPY"})
        state["action_errors"] = [arena._text(error) for error in actions["errors"][:25]]
        action = actions["events"].get(str(day), {})
        splits = state.setdefault("splits", {})
        splits.update(_splits(action, str(day)))
        state.update(exclude_bars=[], opening_sales={}, awaiting_basis=sorted(splits), basis_since=arena.stamp(at))
        state["actions_hash"] = _actions_hash(action, held)
        for name in sorted(held):
            if action.get(name, {}).get("cash") and not action[name].get("pay_date"):
                _coverage(state, f"Missing dividend payment date for held {name}.")
        state["dividend"] = arena._finite(action.get("SPY", {}).get("cash", 0.), "dividend", minimum=0.)
        state["split"] = arena._finite(action.get("SPY", {}).get("split", 1.), "split", minimum=arena._EPS)
        try:
            for book in books:
                book.waiting_entries = []
                _apply_actions(book, str(day), action)
        except arena.ArenaError as error:
            _halt(db_path, row, at, str(error))
            return False
    if state.get("awaiting_basis"):
        # Retry missing evidence for five minutes from the first poll.
        # A late retry never extends the opening signal window.
        retry = not closing and at - arena._moment(state["basis_since"]) < MAX_GAP
        waiting = []
        for name in state["awaiting_basis"]:
            ex_date, factor = state["splits"][name]
            if (day - date.fromisoformat(ex_date)).days > 420:
                del state["splits"][name]
            elif retry and (not bars.get(name) or _basis_mid(quotes.get(name), at) is None):
                waiting.append(name)
            elif not _basis_matches(bars.get(name), ex_date, factor, quotes.get(name), at):
                state["exclude_bars"].append(name)
                _coverage(state, f"Unverified post-split price basis for {name}.")
        state["awaiting_basis"] = waiting
        first = not waiting
    if not closing:
        excluded = set(state.get("exclude_bars", ())).union(state.get("awaiting_basis", ()))
        if excluded:
            # Remove the candles from protection and rank exits too. A symbol
            # excluded only from new entries could still trigger a false sale.
            bars = {s: history for s, history in bars.items() if s not in excluded}
        if news_fresh is None:
            news_fresh = _news_fresh(db_path, at)
        _check_news(state, at, bounds[0], news_fresh)
    snapshot = arena._Snapshot(at, bars, quotes, events, news)
    if any(snapshot.completed(name) != len(series) for name, series in snapshot.bars.items()):
        raise arena.ArenaError("Expected only completed candles.")
    if closing:
        if not _ends_on(bars.get("SPY"), str(day)):
            raise arena.ArenaError("Waiting for the SPY closing candle.")
        _close(books, snapshot, state)
    else:
        if first:
            prior = _previous(day)
            stale = [s for s in symbols if not _ends_on(bars.get(s), str(prior)) or
                     len(bars[s]) < (ms.MIN_DEFENSIVE_BARS if s in risk.STOP_RISK_EXEMPT else 68)]
            if stale and at - bounds[0] <= ENTRY_WINDOW:
                _coverage(state, "Incomplete daily history for " + ", ".join(stale) + ".")
            if at - bounds[0] > ENTRY_WINDOW or "SPY" in stale:
                _coverage(state, OPEN_GAP)
                state["signal_at"] = arena.stamp(at)
                first = False
            symbols = [s for s in symbols if s not in stale]
        _trading_step(books, snapshot, state, first, symbols, news_fresh)
    return _save(db_path, row, books, previous, state, snapshot, closing=closing)


def _active(db_path):
    with arena._reader(db_path) as db:
        return db.execute("""SELECT c.*, e.started_at, e.status, e.profile_id FROM arena_experiments e
            JOIN arena_comparisons c ON c.experiment_id=e.id WHERE e.status='running'""").fetchall()


def _problem(db_path, row, now, error):
    # Provider messages can contain private data. Never save or log them.
    detail = str(error) if isinstance(error, arena.ArenaError) else type(error).__name__
    with arena.transaction(db_path) as db:
        db.execute("""UPDATE arena_comparisons SET health='blocked', checked_at=?, detail=?
                      WHERE experiment_id=? AND progress_json=?""",
                   (arena.stamp(now), arena._text(detail), row["experiment_id"], row["progress_json"]))


def _daily_series(rows, through):
    series = {}
    for record in rows:
        day = history._et(record["ts_ms"]).date()
        bounds = session_bounds(day)
        if bounds and day <= through and all((risk._num(record[key]) or 0.) > 0 for key in ("open", "high", "low", "close")):
            series[day] = dict(record, timestamp=arena.stamp(bounds[0]), interval="1d")
    return [series[key] for key in sorted(series)[-263:]]


def _cached_bars(db_path, symbols, through):
    end = history._midnight_et_ms(through + timedelta(days=1))
    with arena._reader(db_path) as db:
        return {s: _daily_series(db.execute(
            """SELECT ts_ms, open, high, low, close, volume FROM history_bars
               WHERE symbol=? AND interval='1d' AND source='schwab' AND session='regular' AND ts_ms<?
               ORDER BY ts_ms DESC LIMIT 263""", (s, end)), through) for s in symbols}


async def _daily(db_path, symbols, through, *, refresh=()):
    """Use shared settled bars first. An Arena without any paper run can warm itself via GETs."""
    bars = await asyncio.to_thread(_cached_bars, db_path, [s for s in symbols if s not in refresh], through)
    start, end = (history._midnight_et_ms(through + timedelta(days=offset)) for offset in (-420, 1))
    for name in symbols:
        if _ends_on(bars.get(name), str(through)) and len(bars[name]) >= 258:
            continue
        fetched = await history.fetch_schwab(name, "1d", start, end)
        bars[name] = _daily_series([*bars.get(name, []), *fetched], through)
        await asyncio.sleep(.5)
    return bars


async def _history_for(db_path, cache, through, today, refresh):
    """A settled candle cached yesterday may change basis before today's open."""
    if cache.get("through") != through:
        cache.update(through=through, bars=await _daily(db_path, universe.CURATED_SYMBOLS, through, refresh=refresh),
                     refreshed=set(refresh), refresh_date=today)
    elif refresh:
        if cache.get("refresh_date") != today:
            cache.update(refreshed=set(), refresh_date=today)
        missing = set(refresh) - cache["refreshed"]
        if missing:
            cache["bars"].update(await _daily(db_path, sorted(missing), through, refresh=missing))
            cache["refreshed"].update(missing)
    return cache["bars"]


def _news_fresh(db_path, now):
    from . import news_store
    return news_store.coverage(db_path, None, as_of_utc=now)["status"] == "fresh"


def _verdicts(db_path, symbols, now):
    from . import news_store, news_watch
    events, news = {}, {}
    for name in symbols:
        events[name] = ms.read_event_status(name, now, db_path=db_path, window_trading_days=CONFIG.blackout_trading_days)
        watched = news_watch.status(name, "long", arena.stamp(now - timedelta(days=7)), now)
        if watched and watched["state"] == "active" and watched["material"] and watched["effect"] == "adverse":
            news[name] = {"status": "adverse"}
            continue
        record = news_store.latest_verdict(db_path, name, as_of_utc=now)
        if not record or record["materiality"] != "material" or record["verdict"] != "adverse":
            continue
        context = record.get("context") or {}
        start = arena._moment(context.get("acts_from") or record["as_of_utc"])
        if context.get("side") in (None, "long") and start <= now <= start + timedelta(seconds=news_watch.ACT_SECONDS):
            news[name] = {"status": "adverse", "as_of_utc": record["as_of_utc"]}
    return events, news


async def run_once(db_path, cache, *, clock=lambda: datetime.now(UTC)):
    """One GET snapshot for all running comparisons. No provider waits under a database lock."""
    from . import schwab
    now = clock()
    today = now.astimezone(EASTERN).date()
    bounds = session_bounds(today)
    active = await asyncio.to_thread(_active, db_path)
    if not active:
        cache.clear()
        return
    symbols = universe.CURATED_SYMBOLS
    current, actions, refresh, awaiting = [], {}, set(), set()
    for row in active:
        state = json.loads(row["progress_json"])
        if state.get("code_signature") != CODE_SIGNATURE:
            await asyncio.to_thread(_halt, db_path, row, now, "Frozen code signature changed.")
            continue
        pending = state.get("day")
        if pending and pending != state.get("last_close"):
            day = date.fromisoformat(pending)
            closed = session_bounds(day)[1]
            if now >= closed + timedelta(milliseconds=history.DAILY_SETTLE_MS):
                try:
                    bars = await _history_for(db_path, cache, day, day, state.get("splits", {}))
                    await asyncio.to_thread(advance, db_path, row["experiment_id"], as_of=closed, bars=bars,
                                            quotes={}, events={}, news={}, closing=True)
                except Exception as error:
                    cache.clear()
                    await asyncio.to_thread(_problem, db_path, row, now, error)
                    continue
        if state.get("pending_actions") and cache.get(row["experiment_id"], now) <= now:
            cache[row["experiment_id"]] = now + timedelta(minutes=15)
            try:
                await asyncio.to_thread(_verify_actions, db_path, row["experiment_id"], today)
            except Exception as error:
                await asyncio.to_thread(_problem, db_path, row, now, error)
        if bounds and bounds[0] <= now < bounds[1] and arena._moment(row["started_at"]) <= bounds[0]:
            refresh.update(state.get("splits", {}))
            awaiting.update(state.get("awaiting_basis", ()))
            if state.get("day") != str(today):
                try:
                    found = await asyncio.to_thread(_opening_actions, db_path, row, str(today))
                    actions[row["experiment_id"]] = found
                    refresh.update(_splits(found["events"].get(str(today), {}), str(today)))
                except Exception as error:
                    await asyncio.to_thread(_problem, db_path, row, now, error)
                    continue
            current.append(row)
    if not current:
        return
    try:
        # Intraday protection needs only live bids. A restart at midday must
        # not wait for 37 daily history requests before checking the stops.
        bars = {}
        if now <= bounds[0] + 2 * ENTRY_WINDOW:
            bars = await _history_for(db_path, cache, _previous(today), today, refresh)
        elif (actions or awaiting) and refresh:
            # A late first poll cannot trade an opening signal. Only known
            # split series need fresh candles to check their price basis.
            try:
                needed = refresh if actions else awaiting
                bars = await _daily(db_path, sorted(needed), _previous(today), refresh=needed)
            except Exception:
                # Retry on the next poll while still processing fresh bids.
                bars = {}
        events, news = await asyncio.to_thread(_verdicts, db_path, symbols, clock())
        news_fresh = await asyncio.to_thread(_news_fresh, db_path, clock())
        quotes = await schwab.get_client().level_one_quotes(list(symbols))
        now = clock()
        if now >= bounds[1]:
            return
        if not quotes:
            raise arena.ArenaError("No regular-session quotes.")
    except Exception as error:
        for row in current:
            await asyncio.to_thread(_problem, db_path, row, now, error)
        return
    for row in current:
        try:
            await asyncio.to_thread(advance, db_path, row["experiment_id"], as_of=now, bars=bars,
                                    quotes=quotes, events=events, news=news, news_fresh=news_fresh,
                                    actions=actions.get(row["experiment_id"]))
        except Exception as error:
            await asyncio.to_thread(_problem, db_path, row, now, error)


async def run(db_path):
    """Lifespan task. Cancellation propagates and the next start resumes the last atomic point."""
    cache = {}
    while True:
        try:
            await run_once(db_path, cache)
        except Exception as error:
            log.warning("Shadow Arena cycle failed (%s).", type(error).__name__)
        await asyncio.sleep(POLL_SECONDS)
