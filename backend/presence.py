"""Per-profile presence and the "Welcome back" summary of server-side automation while the user was away.

The browser only displays this summary. Every number is computed here from existing tables with indexed,
time-bounded reads of the away window (``since`` .. ``until``); no request scans the full history. The window is
capped at ``MAX_WINDOW`` so a very old ``last_seen_at`` cannot turn into an unbounded read.

Once per absence: an absence starts at ``last_seen_at``. Dismissing records ``last_welcome_dismissed_at``; the
summary stays hidden while that dismissal is newer than the last heartbeat, and the next heartbeat starts the
next absence.
"""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import re
import sqlite3

from .paper import stamp, transaction

DEFAULT_THRESHOLD_MINUTES = 30
MIN_THRESHOLD_MINUTES = 5
MAX_THRESHOLD_MINUTES = 1440
MAX_WINDOW = timedelta(days=14)
OPTION_MULTIPLIER = 100
TERMINAL_TICKET = ("cancelled", "canceled", "rejected", "expired", "failed")
RESTART_PREFIX = "Backend restarted"
EXIT_KEYS = {
    "stop_loss": "stops", "take_profit": "take_profits", "trailing_stop": "trailing",
    "zero_dte_flatten": "zero_dte_flatten", "time_cutoff": "time_cutoff", "position_closed": "manual",
}
_GATE_PATTERNS = (
    (re.compile(r"(?:liquidity|freshness) (?:gates|overrides)(?::\s*(?P<codes>[a-z0-9_, ]+))?"), None),
    (re.compile(r"Risk budget is smaller"), "risk_budget"),
    (re.compile(r"Cash does not cover"), "insufficient_cash"),
)


def clamp_threshold(value):
    """Minutes as an int in [5, 1440]; missing or invalid input uses the 30-minute default."""
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD_MINUTES
    return max(MIN_THRESHOLD_MINUTES, min(MAX_THRESHOLD_MINUTES, minutes))


def _now(now):
    return (now or datetime.now(UTC)).astimezone(UTC)


def _parse(value):
    if not value:
        return None
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _dec(value):
    try:
        out = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return out if out.is_finite() else None


def _money(value):
    return str(value.quantize(Decimal("0.01")))


def _exists(connection, name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'index') AND name = ?", (name,)
    ).fetchone() is not None


def _require_profile(connection, profile_id):
    if not connection.execute("SELECT 1 FROM workstation_profiles WHERE id = ?", (profile_id,)).fetchone():
        raise LookupError("Profile not found.")


def record_presence(db_path, profile_id, *, now=None):
    """Heartbeat: one indexed upsert of ``last_seen_at``."""
    moment = stamp(_now(now))
    with transaction(db_path) as connection:
        _require_profile(connection, profile_id)
        connection.execute(
            """INSERT INTO profile_presence (profile_id, last_seen_at) VALUES (?, ?)
               ON CONFLICT(profile_id) DO UPDATE SET last_seen_at = excluded.last_seen_at""",
            (profile_id, moment),
        )
    return {"profile_id": profile_id, "last_seen_at": moment}


def dismiss_welcome(db_path, profile_id, *, now=None):
    """Mark the current absence's summary as seen. The user is present now, so this also counts as a heartbeat."""
    moment = stamp(_now(now))
    with transaction(db_path) as connection:
        _require_profile(connection, profile_id)
        connection.execute(
            """INSERT INTO profile_presence (profile_id, last_seen_at, last_welcome_dismissed_at) VALUES (?, ?, ?)
               ON CONFLICT(profile_id) DO UPDATE SET last_welcome_dismissed_at = excluded.last_welcome_dismissed_at""",
            (profile_id, moment, moment),
        )
    return {"profile_id": profile_id, "last_welcome_dismissed_at": moment}


def _empty(threshold, since=None, until=None, away_minutes=0):
    return {
        "away": False, "since": since, "until": until, "away_minutes": away_minutes,
        "threshold_minutes": threshold, "truncated": False,
        "orders": {"count": 0, "buys": 0, "sells": 0, "filled": 0, "rejected_or_skipped": 0},
        "pnl": {"realized_total": "0.00", "by_book": []},
        "runs": [],
        "exits": {key: 0 for key in ("stops", "take_profits", "trailing", "zero_dte_flatten", "time_cutoff", "manual")},
        "gates": {"rejections": 0, "top_codes": []},
        "notes": [],
    }


def gate_codes(reason):
    """Gate rejection codes found in a skipped job's reason, or [] when the skip was not a gate rejection."""
    text = str(reason or "")
    for pattern, fixed in _GATE_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        if fixed:
            return [fixed]
        codes = [c.strip() for c in (match.group("codes") or "").split(",") if c.strip()]
        return codes or ["liquidity"]
    return []


def _summarize(connection, profile_id, since, until, threshold):
    lo, hi = stamp(since), stamp(until)
    summary = _empty(threshold)
    books = {row[0]: row[1] for row in connection.execute(
        "SELECT id, name FROM paper_portfolios WHERE profile_id = ? ORDER BY rowid", (profile_id,))}
    if not books:
        return summary, {"activity": 0, "active_runs": 0, "errors": 0}
    marks = ",".join("?" * len(books))
    ids = list(books)
    per_book = {book: {"orders": 0, "realized": Decimal(0)} for book in books}
    orders = summary["orders"]

    for book, side, status, count in connection.execute(
            f"""SELECT account_id, side, status, COUNT(*) FROM paper_orders
                WHERE account_id IN ({marks}) AND submitted_at >= ? AND submitted_at < ?
                GROUP BY account_id, side, status""", (*ids, lo, hi)):
        per_book[book]["orders"] += count
        orders["count"] += count
        orders["buys"] += count if side == "buy" else 0
        orders["sells"] += count if side in ("sell", "close") else 0
        orders["filled"] += count if status == "filled" else 0
        orders["rejected_or_skipped"] += count if status == "rejected" else 0
    if _exists(connection, "tickets"):
        for book, side, status, count in connection.execute(
                f"""SELECT book, side, status, COUNT(*) FROM tickets
                    WHERE book IN ({marks}) AND submitted >= ? AND submitted < ?
                    GROUP BY book, side, status""", (*ids, lo, hi)):
            per_book[book]["orders"] += count
            orders["count"] += count
            orders["buys"] += count if str(side).upper() == "BUY" else 0
            orders["sells"] += count if str(side).upper() == "SELL" else 0
            orders["filled"] += count if status == "filled" else 0
            orders["rejected_or_skipped"] += count if status in TERMINAL_TICKET else 0

    exits = summary["exits"]
    if _exists(connection, "automation_positions"):
        for book, reason, instrument, quantity, entry, price, plan in connection.execute(
                f"""SELECT book, exit_reason, instrument, quantity, entry_price, exit_price, exit_plan FROM automation_positions
                    WHERE book IN ({marks}) AND closed_at >= ? AND closed_at < ? AND status = 'closed'""",
                (*ids, lo, hi)):
            key = EXIT_KEYS.get(reason)
            if key:
                exits[key] += 1
            # Realized P&L counts only automated positions (stock and option); manual trades are
            # left out and stay visible in the portfolio window.
            if None not in (_dec(entry), _dec(price)):
                try:
                    sign = -1 if json.loads(plan or "{}").get("side") == "short" else 1
                except (TypeError, ValueError):
                    sign = 1
                multiplier = OPTION_MULTIPLIER if instrument == "option" else 1
                per_book[book]["realized"] += sign * (_dec(price) - _dec(entry)) * int(quantity or 0) * multiplier
        errors = connection.execute(
            f"SELECT COUNT(*) FROM automation_positions WHERE status = 'error' AND book IN ({marks})", ids).fetchone()[0]
    else:
        errors = 0

    gates = summary["gates"]
    code_counts = {}
    run_jobs = {}
    if _exists(connection, "paper_automation_jobs"):
        for run_id, status, reason in connection.execute(
                f"""SELECT run_id, status, reason FROM paper_automation_jobs
                    WHERE book IN ({marks}) AND cutoff >= ? AND cutoff < ?""", (*ids, lo, hi)):
            entry = run_jobs.setdefault(run_id, {"candles": 0, "restarted": False, "stop_reason": None})
            entry["candles"] += 1
            text = str(reason or "")
            if text.startswith(RESTART_PREFIX):
                entry["restarted"] = True
            if status in ("skipped", "no_order"):
                codes = gate_codes(text)
                if codes:
                    gates["rejections"] += 1
                    for code in codes:
                        code_counts[code] = code_counts.get(code, 0) + 1
                elif status == "skipped":
                    orders["rejected_or_skipped"] += 1
                    if text.startswith(("Paper automation stopped", "A new automation run replaced")):
                        entry["stop_reason"] = text
    gates["top_codes"] = [{"code": code, "count": count} for code, count in
                          sorted(code_counts.items(), key=lambda item: (-item[1], item[0]))[:5]]

    runs = []
    if _exists(connection, "paper_automation_runs"):
        wanted = {row[0] for row in connection.execute(
            f"""SELECT id FROM paper_automation_runs WHERE book IN ({marks})
                AND (enabled = 1 OR (started_at >= ? AND started_at < ?))""", (*ids, lo, hi))}
        wanted.update(run_jobs)
        settings = _exists(connection, "automation_run_settings")
        members = _exists(connection, "run_symbols")
        pausable = "paused_at" in {r[1] for r in connection.execute("PRAGMA table_info(paper_automation_runs)")}
        for run_id in sorted(wanted):
            run = connection.execute(
                "SELECT id, book, symbol, strategy, enabled, started_at, replay_start, "
                + ("paused_at" if pausable else "NULL") + " FROM paper_automation_runs WHERE id = ?",
                (run_id,)).fetchone()
            if not run or run[1] not in books:
                continue
            symbols = [r[0] for r in connection.execute(
                "SELECT ticker FROM run_symbols WHERE run = ? ORDER BY rowid", (run_id,))] if members else []
            chosen = connection.execute("SELECT strategy FROM automation_run_settings WHERE run = ?",
                                        (run_id,)).fetchone() if settings else None
            jobs = run_jobs.get(run_id, {"candles": 0, "restarted": False, "stop_reason": None})
            runs.append({
                "run": run_id, "book": run[1], "book_name": books[run[1]],
                "symbols": symbols or [run[2]], "strategy": chosen[0] if chosen else run[3],
                "status": ("paused" if run[7] else "running") if run[4] else "stopped", "replay": run[6] is not None,
                "started_at": run[5], "candles": jobs["candles"],
                "resumed_after_restart": bool(jobs["restarted"] and run[4]),
                "restarted": bool(jobs["restarted"]), "stop_reason": jobs["stop_reason"],
            })
    runs.sort(key=lambda item: (item["status"] != "running", item["book_name"], item["started_at"]))
    summary["runs"] = runs

    total = Decimal(0)
    for book in ids:
        item = per_book[book]
        total += item["realized"]
        if item["orders"] or item["realized"]:
            summary["pnl"]["by_book"].append(
                {"book": book, "name": books[book], "realized": _money(item["realized"]), "orders": item["orders"]})
    summary["pnl"]["realized_total"] = _money(total)
    activity = orders["count"] + sum(exits.values()) + gates["rejections"] + sum(r["candles"] for r in runs)
    active_runs = sum(1 for r in runs if r["status"] == "running")
    return summary, {"activity": activity, "active_runs": active_runs, "errors": errors, "total": total}


def _plural(count, word, plural=None):
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def build_notes(summary, facts):
    """Severity-tagged sentences. good = green, warn = amber, bad = red, info = neutral."""
    notes = []
    total = facts.get("total", Decimal(0))
    orders, exits, gates = summary["orders"], summary["exits"], summary["gates"]
    if facts.get("errors"):
        notes.append({"severity": "bad", "text": _plural(facts["errors"], "managed position") +
                      " could not exit and need manual action."})
    if total < 0:
        notes.append({"severity": "bad", "text": f"Realized a loss of ${_money(-total)} while you were away."})
    elif total > 0:
        notes.append({"severity": "good", "text": f"Realized a gain of ${_money(total)} while you were away."})
    elif orders["filled"]:
        notes.append({"severity": "info", "text": "Fills while you were away left realized P&L unchanged."})
    if exits["take_profits"]:
        notes.append({"severity": "good", "text": _plural(exits["take_profits"], "take-profit exit") + " hit."})
    if exits["stops"]:
        notes.append({"severity": "warn", "text": _plural(exits["stops"], "stop-loss exit") + " triggered."})
    if exits["trailing"]:
        notes.append({"severity": "info", "text": _plural(exits["trailing"], "trailing-stop exit") + "."})
    if exits["zero_dte_flatten"]:
        notes.append({"severity": "info", "text": _plural(exits["zero_dte_flatten"], "0DTE position") +
                      " flattened before the close."})
    if exits["manual"]:
        notes.append({"severity": "info", "text": _plural(exits["manual"], "managed position") +
                      " closed outside the exit engine."})
    if orders["rejected_or_skipped"]:
        notes.append({"severity": "warn", "text": _plural(orders["rejected_or_skipped"], "order or candle",
                                                          "orders or candles") + " rejected or skipped."})
    if gates["rejections"]:
        top = gates["top_codes"][0]["code"] if gates["top_codes"] else "gate"
        notes.append({"severity": "warn", "text": _plural(gates["rejections"], "entry", "entries") +
                      f" blocked by risk or liquidity gates (most often {top})."})
    for run in summary["runs"]:
        label = f"{', '.join(run['symbols'])} on {run['book_name']}"
        if run["resumed_after_restart"]:
            notes.append({"severity": "info", "text": f"The backend restarted; {label} resumed with the next candle."})
        elif run["restarted"] and run["status"] == "stopped":
            notes.append({"severity": "warn", "text": f"The backend restarted and {label} stopped."})
        elif run["status"] == "stopped" and run["stop_reason"]:
            notes.append({"severity": "warn", "text": f"{label} stopped: {run['stop_reason']}"})
    if facts.get("active_runs") and not orders["count"]:
        notes.append({"severity": "info", "text": "Automation kept running and placed no orders."})
    if summary.get("truncated"):
        notes.append({"severity": "info", "text": f"Summary covers only the last {MAX_WINDOW.days} days."})
    return notes


def schwab_reminder():
    """A note when the Schwab refresh token is near or past its fixed 7-day life; reads the local token only."""
    try:
        from . import schwab
        status = schwab.get_client().status()
    except Exception:  # noqa: BLE001 - a reminder must never break the summary
        return None
    state, days = status.get("state"), status.get("refresh_days_left")
    if state == "expired":
        return {"severity": "bad", "text": "Your Schwab login has expired. Open Technical and log in again to restore Schwab data."}
    if state == "expiring" and isinstance(days, (int, float)):
        hours = max(1, int(days * 24))
        return {"severity": "warn", "text": f"Your Schwab login expires in about {hours} hour{'s' if hours != 1 else ''}. "
                                            "Open Technical and log in again (about 20 seconds)."}
    return None


def welcome_back(db_path, profile_id, threshold_minutes=DEFAULT_THRESHOLD_MINUTES, *, now=None):
    """Summary of the away window, ``away`` true only past the threshold with activity or an active run."""
    threshold = clamp_threshold(threshold_minutes)
    until = _now(now)
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        _require_profile(connection, profile_id)
        if not _exists(connection, "profile_presence"):
            return _empty(threshold, until=stamp(until))
        row = connection.execute(
            "SELECT last_seen_at, last_welcome_dismissed_at FROM profile_presence WHERE profile_id = ?",
            (profile_id,)).fetchone()
        if not row:
            return _empty(threshold, until=stamp(until))
        seen, dismissed = _parse(row[0]), _parse(row[1])
        away_minutes = max(0, int((until - seen).total_seconds() // 60))
        if away_minutes < threshold or (dismissed and dismissed >= seen):
            return _empty(threshold, since=stamp(seen), until=stamp(until), away_minutes=away_minutes)
        since = max(seen, until - MAX_WINDOW)
        summary, facts = _summarize(connection, profile_id, since, until, threshold)
    active = bool(facts["activity"] or facts["active_runs"] or facts["errors"])
    reminder = schwab_reminder()
    summary.update(since=stamp(seen), until=stamp(until), away_minutes=away_minutes, truncated=since > seen,
                   away=active or reminder is not None)
    summary["notes"] = build_notes(summary, facts) if active else []
    if reminder:
        summary["notes"].append(reminder)
    return summary
