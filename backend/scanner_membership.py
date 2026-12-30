"""Apply an opt-in scanner shortlist to the current local paper run."""

from datetime import UTC, datetime, timedelta
import json
import re
from typing import Literal

from . import option_chain, ticker_ranking
from .paper import position, transaction

SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,11}")
MANAGED_LIMIT = 3
# streaks_json key holding each managed ticker's admission generation ("<time>|<scan id>"), kept apart from the
# 24-entry change log, which can drop it. A removal ends it and a readmission starts a new one; owner confirmations
# are bound to it (strategy_selection.run_context), so consent never carries across a removal and readmission.
ADMITTED = "_admitted"
RUN_LIMIT = 30
ADMIT_SCORE = 3
RETAIN_SCORE = 2
READMIT_DELAY = timedelta(minutes=30)


def _eligible_run(connection, profile, book):
    return connection.execute(
        """SELECT r.id, s.mode FROM paper_portfolios p
           JOIN paper_automation_runs r ON r.book=p.id
           JOIN run_symbols s ON s.run=r.id AND s.ticker=r.symbol
           WHERE p.profile_id=? AND p.id=? AND r.enabled=1 AND r.replay_start IS NULL
           AND s.mode IN ('openai', 'auto') AND NOT EXISTS(SELECT 1 FROM sandbox_book WHERE book=p.id)""",
        (profile, book),
    ).fetchone()


def run_state(connection, run):
    row = connection.execute("SELECT * FROM scanner_membership WHERE run=?", (run,)).fetchone() if run else None
    streaks = json.loads(row["streaks_json"]) if row and row["streaks_json"] else {}
    exclusions = streaks.get("_exclusions") if isinstance(streaks, dict) else []
    return {
        "run_id": run,
        "enabled": bool(row and row["enabled_since"]),
        "managed_symbols": json.loads(row["managed_json"]) if row else [],
        "changes": json.loads(row["changes_json"]) if row else [],
        "exclusions": exclusions if isinstance(exclusions, list) else [],
    }


def portfolio_state(connection, profile, book):
    if not connection.execute("SELECT 1 FROM paper_portfolios WHERE id=? AND profile_id=?", (book, profile)).fetchone():
        raise LookupError("Portfolio not found for this profile.")
    run = _eligible_run(connection, profile, book)
    return run_state(connection, run["id"] if run else None)


def update(db, profile, book: str, expected_run: str, enabled: bool):
    with transaction(db) as connection:
        state = portfolio_state(connection, profile, book)
        if state["run_id"] != expected_run:
            raise ValueError("The active paper automation changed. Refresh before changing scanner membership.")
        if state["enabled"] != enabled:
            # Streaks restart, but admission generations stay with the tickers that are still managed.
            row = connection.execute("SELECT streaks_json FROM scanner_membership WHERE run=?", (expected_run,)).fetchone()
            try:
                prior = json.loads(row[0]) if row and row[0] else {}
            except ValueError:
                prior = {}
            saved = prior.get(ADMITTED) if isinstance(prior, dict) else None
            kept = json.dumps({ADMITTED: saved} if isinstance(saved, dict) and saved else {})
            connection.execute(
                """INSERT INTO scanner_membership(run, enabled_since) VALUES (?,?)
                   ON CONFLICT(run) DO UPDATE SET enabled_since=excluded.enabled_since, streaks_json=?""",
                (expected_run, datetime.now(UTC).isoformat() if enabled else None, kept),
            )
        return run_state(connection, expected_run)


def _protected(connection, book, run, symbol, option_underlyings):
    return (
        symbol in option_underlyings
        or position(connection, book, symbol)["shares"] > 0
        or connection.execute(
            "SELECT 1 FROM paper_orders WHERE account_id=? AND symbol=? AND status='pending'", (book, symbol),
        ).fetchone()
        or connection.execute(
            """SELECT 1 FROM automation_positions WHERE book=? AND symbol=?
               AND status IN ('pending','open','exiting','error')""", (book, symbol),
        ).fetchone()
        or connection.execute(
            """SELECT 1 FROM paper_automation_jobs WHERE run_id=? AND symbol=?
               AND status IN ('preparing','awaiting_capture','analyzing','pending','routing','submitted')""",
            (run, symbol),
        ).fetchone()
    )


def _option_underlyings(connection, book):
    symbols = set()
    for code, in connection.execute("SELECT code FROM contracts WHERE book=? AND qty>0", (book,)):
        try:
            symbols.add(option_chain.contract(code)["underlying"])
        except ValueError:
            # An unidentified contract prevents safe removals in this portfolio.
            return None
    return symbols


def _admissions(streaks, managed):
    saved = streaks.get(ADMITTED) if isinstance(streaks, dict) else None
    return {symbol: value for symbol, value in (saved.items() if isinstance(saved, dict) else ())
            if symbol in managed and isinstance(value, str)}


def admissions(connection, run):
    """{ticker: admission generation} of a run's scanner-managed tickers (None for one admitted before generations
    were kept); owner-added tickers are absent."""
    row = connection.execute("SELECT managed_json, streaks_json FROM scanner_membership WHERE run=?", (run,)).fetchone()
    if not row:
        return {}
    try:
        managed = set(json.loads(row[0] or "[]"))
        kept = _admissions(json.loads(row[1] or "{}"), managed)
    except (TypeError, ValueError):
        return {}
    return {symbol: kept.get(symbol) for symbol in managed}


def _next_streak(previous, row, direction, limit):
    count, bar = previous.get(row["symbol"], [0, None])
    if bar and datetime.fromisoformat(row["bar_time"]) - datetime.fromisoformat(bar) > timedelta(minutes=45):
        count = 0
    return min(limit, max(0, direction * count) + (bar != row["bar_time"]))


def _change(changes, symbol, action: Literal["added", "removed"], scan_id, now, reason=None):
    item = {"symbol": symbol, "action": action, "scan_id": scan_id, "at": now.isoformat()}
    if reason:
        item["reason"] = reason
    changes.insert(0, item)


def _book_held_symbols(connection, book, option_underlyings):
    held = set(option_underlyings or ())
    for row in connection.execute(
        "SELECT symbol FROM paper_positions WHERE account_id=? AND shares > 0", (book,),
    ):
        held.add(str(row[0]).upper())
    for row in connection.execute(
        "SELECT symbol FROM automation_positions WHERE book=? AND status IN ('pending','open','exiting','error')",
        (book,),
    ):
        held.add(str(row[0]).upper())
    return held


def _fresh_rows(rows, now):
    fresh = {}
    for row in rows:
        symbol = row["symbol"]
        age = now - datetime.fromisoformat(row["bar_time"])
        if SYMBOL.fullmatch(symbol) and timedelta(minutes=5) <= age < timedelta(minutes=15):
            fresh[symbol] = row
    return fresh


_OPTED_IN_BOOKS = """SELECT p.id, r.id AS run, r.resumed_at, m.*
           FROM paper_portfolios p JOIN paper_automation_runs r ON r.book=p.id
           JOIN scanner_membership m ON m.run=r.id
           WHERE p.profile_id=? AND m.enabled_since IS NOT NULL AND r.enabled=1 AND r.paused_at IS NULL"""


def _is_options_run(connection, run_id):
    return bool(connection.execute(
        """SELECT 1 FROM option_runs WHERE run=?
           UNION ALL
           SELECT 1 FROM mixed_runs WHERE run=?
           LIMIT 1""",
        (run_id, run_id),
    ).fetchone())


def _rank_key(book, held, members, options_mode):
    return (str(book), frozenset(held), frozenset(members), bool(options_mode))


def precompute_rankings(connection, profile, rows, now, *, return_series=None, option_snapshots=None):
    """Prompt 87 (AC-8): rank each opted-in book's fresh candidates on a reader BEFORE the writer transaction.
    ``reconcile`` reuses a ranking only when that book's holdings, members and mode are unchanged under the lock."""
    fresh = list(_fresh_rows(rows, now).values())
    rankings = {}
    if not fresh:
        return rankings
    for book_id, run_id in [(row[0], row[1]) for row in connection.execute(_OPTED_IN_BOOKS, (profile,)).fetchall()]:
        option_underlyings = _option_underlyings(connection, book_id)
        if option_underlyings is None:
            continue
        members = {row[0] for row in connection.execute("SELECT ticker FROM run_symbols WHERE run=?", (run_id,))}
        held = _book_held_symbols(connection, book_id, option_underlyings)
        options_mode = _is_options_run(connection, run_id)
        rankings[_rank_key(book_id, held, members, options_mode)] = ticker_ranking.rank_instruments(
            fresh, held_symbols=held, active_symbols=members, options_mode=options_mode,
            option_snapshots=option_snapshots, return_series=return_series, now=now)
    return rankings


def reconcile(connection, profile, scan_id, rows, started, now, eligible, *,
              return_series=None, option_snapshots=None, precomputed=None):
    """Run under the same serialized transaction that publishes a current regular-session scan."""
    fresh = _fresh_rows(rows, now)
    books = connection.execute(_OPTED_IN_BOOKS, (profile,)).fetchall()
    for book in books:
        run = _eligible_run(connection, profile, book["id"])
        if (not run or datetime.fromisoformat(book["enabled_since"]) > started
                or book["resumed_at"] and datetime.fromisoformat(book["resumed_at"]) > started):
            continue
        managed = set(json.loads(book["managed_json"]))
        previous = json.loads(book["streaks_json"])
        changes = json.loads(book["changes_json"])
        members = {row[0] for row in connection.execute("SELECT ticker FROM run_symbols WHERE run=?", (run["id"],))}
        managed &= members
        streaks = {}
        admitted = _admissions(previous, managed)
        option_underlyings = _option_underlyings(connection, book["id"])
        if option_underlyings is None:
            continue
        for symbol in sorted(managed):
            row = fresh.get(symbol)
            if row is None or row["score"] >= RETAIN_SCORE:
                continue
            misses = _next_streak(previous, row, 1, 3)
            if misses < 3 or _protected(connection, book["id"], run["id"], symbol, option_underlyings):
                streaks[symbol] = [misses, row["bar_time"]]
                continue
            connection.execute("DELETE FROM run_symbols WHERE run=? AND ticker=?", (run["id"], symbol))
            connection.execute("DELETE FROM automation_signals WHERE run=? AND symbol=?", (run["id"], symbol))
            managed.remove(symbol)
            members.remove(symbol)
            admitted.pop(symbol, None)
            _change(changes, symbol, "removed", scan_id, now,
                    reason="Removed after 3 consecutive low-score scans (no open exposure).")

        recent_removals = {item["symbol"] for item in changes if item["action"] == "removed"
                           and now - datetime.fromisoformat(item["at"]) < READMIT_DELAY}
        is_options_run = _is_options_run(connection, run["id"])
        held_in_book = _book_held_symbols(connection, book["id"], option_underlyings)
        ranked = (precomputed or {}).get(_rank_key(book["id"], held_in_book, members, is_options_run))
        if ranked is None and precomputed is not None:
            # AC-8 follow-up: this book's inputs moved since the precompute (a removal above, a fill). Ranking again
            # would hold the writer lock, so admissions wait for the next scan, which ranks the new inputs outside it.
            # Admission streaks and the shown exclusions carry over unchanged, so the wait never resets a count.
            ranked = []
            for symbol, entry in previous.items():
                if symbol == "_exclusions" or (symbol not in members and isinstance(entry, list) and entry
                                               and entry[0] < 0):
                    streaks.setdefault(symbol, entry)
        elif ranked is None:   # no precompute supplied (direct callers): rank here
            ranked = ticker_ranking.rank_instruments(
                list(fresh.values()),
                held_symbols=held_in_book,
                active_symbols=members,
                options_mode=is_options_run,
                option_snapshots=option_snapshots,
                return_series=return_series,
                now=now,
            )
        exclusions = []
        for row in ranked:
            symbol = row["symbol"]
            label = row.get("label")
            if symbol in members or symbol not in eligible or symbol in recent_removals:
                continue
            if (row["score"] < ADMIT_SCORE or not label or label["attention"] < 0.7
                    or label["catalyst"] or label["regime"] in ("event", "high_vol")):
                continue
            if row.get("excluded"):
                exclusions.append({
                    "symbol": symbol,
                    "overlaps_with": row.get("overlaps_with"),
                    "reason": row.get("excluded_reason") or "Excluded by suitability ranking.",
                    "at": now.isoformat(),
                })
                continue
            overlap = ticker_ranking.overlap_with_held(
                symbol, members | held_in_book, return_series=return_series,
            )
            if overlap:
                exclusions.append({
                    "symbol": symbol,
                    "overlaps_with": overlap["held_symbol"],
                    "reason": overlap["reason"],
                    "at": now.isoformat(),
                })
                continue
            hits = _next_streak(previous, row, -1, 2)
            if (hits < 2 or len(managed) >= MANAGED_LIMIT or len(members) >= RUN_LIMIT
                    or _protected(connection, book["id"], run["id"], symbol, option_underlyings)):
                streaks[symbol] = [-hits, row["bar_time"]]
                continue
            connection.execute("INSERT INTO run_symbols VALUES (?,?,?)", (run["id"], symbol, run["mode"]))
            managed.add(symbol)
            members.add(symbol)
            admitted[symbol] = f"{now.isoformat()}|{scan_id}"
            _change(changes, symbol, "added", scan_id, now, reason=row.get("selection_reason"))
        if exclusions:
            streaks["_exclusions"] = exclusions[:12]
        if admitted:
            streaks[ADMITTED] = dict(sorted(admitted.items()))
        connection.execute(
            "UPDATE scanner_membership SET managed_json=?, streaks_json=?, changes_json=? WHERE run=?",
            (json.dumps(sorted(managed)), json.dumps(streaks), json.dumps(changes[:24]), run["id"]),
        )
