"""Paper-only standing runs, durable session risk and bounded day history."""
import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import logging
import math
from statistics import pstdev

from . import run_pause, venues
from .paper import _last_trade, holdings, imported_mark, imported_value, stamp, transaction
from .timeframes import EASTERN, trading_bounds

log = logging.getLogger(__name__)
PRE_OPEN_MINUTES = 15
DAILY_LOSS = {"conservative": Decimal(".01"), "balanced": Decimal(".02"), "aggressive": Decimal(".03")}
LIMIT_REASON = "Daily portfolio loss limit reached. New entries are blocked for this session."
ACCOUNT_REASON = "Daily account loss limit reached. New entries are blocked for this session."


def lifecycle_state(run, now=None):
    """Task H contract. Takes a run mapping or sqlite row, performs no I/O."""
    now = now or datetime.now(UTC)
    market = run_pause.market(now)
    paused = "paused_at" in run.keys() and run["paused_at"]
    state = "stopped" if not run["enabled"] else "paused" if paused else (
        "running" if market["open"] or ("replay_start" in run.keys() and run["replay_start"] is not None)
        else "waiting_open")
    return {"state": state, "next_open": market["next_open"] if state == "waiting_open" else None}


def _day(now):
    return now.astimezone(EASTERN).date().isoformat()


def arm(db_path):
    """Require a prepared day on every live entry path when the workstation engine runs."""
    with transaction(db_path) as c:
        c.execute("INSERT OR IGNORE INTO standing_runtime VALUES (1)")


def armed(c):
    return c.execute("SELECT 1 FROM standing_runtime WHERE id=1").fetchone() is not None


def settings(c, run):
    row = c.execute("SELECT version,settings FROM standing_versions WHERE run=? ORDER BY version DESC LIMIT 1",
                    (run,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, {})


def portfolio_setting(c, book, name, default):
    row = c.execute("SELECT id FROM paper_automation_runs WHERE book=? AND enabled=1 AND replay_start IS NULL",
                    (book,)).fetchone()
    if row:
        return settings(c, row[0])[1].get(name, default)
    return default


def position_settings(c, row):
    """Read the immutable entry configuration for an existing position."""
    if "entry_job" not in row.keys() or not row["entry_job"]:
        return None
    found = c.execute("""SELECT v.settings FROM paper_automation_jobs j JOIN standing_versions v
                         ON v.run=j.run_id AND v.version=COALESCE(j.settings_version,1)
                         WHERE j.id=?""", (row["entry_job"],)).fetchone()
    return json.loads(found[0]) if found else None


def snapshot_settings(c, run, limits=None):
    from . import paper_automation as pa, run_handoff
    row = pa._run(c, run)
    saved = run_handoff.settings(c, row["book"]) or {}
    saved["risk_level"] = pa.risk_level(c, row["book"])
    saved["webull_paper"] = bool(venues.linked(c, row["book"]))
    saved.update(limits or {})
    settings_row = c.execute("SELECT mode FROM automation_run_settings WHERE run=?", (run,)).fetchone()
    saved["automation_mode"] = settings_row["mode"] if settings_row else "legacy"
    saved["legacy_mode"] = saved["automation_mode"] == "legacy"
    return saved


def record_version(c, run, data, now):
    from . import paper_automation as pa

    row = c.execute("SELECT mode, horizon FROM automation_run_settings WHERE run=?", (run,)).fetchone()
    if row and row["mode"] != "legacy":
        pa.validate_automation_mode(row["mode"], data.get("horizon", row["horizon"]),
                                    options=data.get("options", False), mixed=data.get("mixed", False),
                                    multi_day_options_sleeve=data.get("multi_day_options_sleeve", False))
        if row["mode"] == "active" and (data.get("allow_overnight") is False or (
                (data.get("horizon_mode") or "pinned") != "auto" and data.get("horizon") not in ("swing", "multi_sleeve"))):
            raise ValueError("Active automation requires a swing or multi-sleeve horizon with overnight holds.")
    version, old = settings(c, run)
    changed = sorted(key for key in data.keys() | old.keys() if data.get(key) != old.get(key))
    if version and not changed:
        return version
    version = (version or 0) + 1
    c.execute("INSERT INTO standing_versions VALUES (?,?,?,?,?)",
              (run, version, stamp(now), json.dumps(data), json.dumps(changed)))
    return version


def holding_value(c, book, symbol, shares, basis):
    """(value in portfolio_equity, value for the loss limit) of one local holding. portfolio_equity uses the last trade,
    or the cost of a holding that never traded. Until a trade follows a CSV import, the loss limit uses the price the
    import was recorded at, so the first later print cannot turn the difference into a gain or a loss. Shares filled
    after the import count at their fill price (paper.imported_value)."""
    trade = _last_trade(c, symbol)
    engine = Decimal(str(trade["price"])) * shares if trade and trade["price"] is not None else Decimal(str(basis))
    imported = imported_mark(c, book, symbol)
    if not imported or (trade and trade["source_time_ms"] > datetime.fromisoformat(imported[1]).timestamp() * 1000):
        return engine, engine
    return engine, imported_value(c, book, symbol, shares, imported["price"], imported["last_order"])


def _last_import(c, book):
    return c.execute("SELECT max(applied_at) FROM portfolio_adjustments WHERE book=?", (book,)).fetchone()[0]


def _equity(c, book, now):
    from . import paper_automation as pa
    link = venues.linked(c, book)
    if link:
        remote = json.loads(link["snapshot"])
        synced = run_pause._parse(remote.get("synced"))
        if not synced or abs(now - synced) > run_pause.DATA_STALE:
            return None
        value = remote.get("value")
    else:
        value = (pa.portfolio_equity(c, book) or {}).get("equity")
        if value is not None and _last_import(c, book):
            marks = [holding_value(c, book, row["symbol"], row["shares"], row["cost_basis"])
                     for row in holdings(c, book)]
            value = Decimal(value) + sum((ours - engine for engine, ours in marks), Decimal(0))
    return pa.risk_rules._dec(value)


def _net_equity(c, book, now, row):
    equity = _equity(c, book, now)
    if equity is None:
        return None
    if not venues.linked(c, book):
        # Equity already includes every committed deposit and import, so none is skipped for being newer than ``now``:
        # a pass that read its clock before one of them would see a false gain or loss.
        flows = c.execute("SELECT amount FROM portfolio_contributions WHERE portfolio_id=? AND added_at>?",
                          (book, row["started_at"]))
        equity -= sum((Decimal(flow[0]) for flow in flows), Decimal(0))
        # Imported holdings are contributions in kind.
        flows = c.execute("SELECT equity_value FROM portfolio_adjustments WHERE book=? AND applied_at>?",
                          (book, row["started_at"]))
        equity -= sum((Decimal(flow[0]) for flow in flows), Decimal(0))
    return equity


def _cancel_book(c, book, reason):
    # The Webull monitor sees the durable block and cancels only automated BUYs.
    orders = c.execute("""UPDATE paper_orders SET status='rejected', reason=?
        WHERE account_id=? AND side='buy' AND status='pending' AND id IN
        (SELECT order_id FROM paper_automation_jobs WHERE book=? AND status='pending') RETURNING id""",
        (reason, book, book)).fetchall()
    c.executemany("UPDATE paper_automation_jobs SET status='skipped',reason=? WHERE order_id=?",
                  [(reason, order[0]) for order in orders])


def _read_day(c, book, session):
    return c.execute("SELECT * FROM standing_portfolio_days WHERE book=? AND session=?", (book, session)).fetchone()


def _ensure_day(c, book, now):
    session = _day(now)
    if _read_day(c, book, session) is not None:
        return True
    equity = _equity(c, book, now)
    if equity is None or equity <= 0:
        return False
    # The baseline already holds deposits and imports committed before this transaction, even if ``now`` is earlier.
    [deposited] = c.execute("SELECT max(added_at) FROM portfolio_contributions WHERE portfolio_id=?", (book,)).fetchone()
    started = max(stamp(now), _last_import(c, book) or "", deposited or "")
    c.execute("""INSERT INTO standing_portfolio_days
        (book,session,started_at,baseline,equity,peak) VALUES (?,?,?,?,?,?)""",
              (book, session, started, str(equity), str(equity), str(equity)))
    return True


def _profile(c, book):
    row = c.execute("SELECT profile_id FROM paper_portfolios WHERE id=?", (book,)).fetchone()
    return row[0] if row else None


def _account_blocked(c, profile, session):
    return c.execute("SELECT 1 FROM standing_account_days WHERE profile=? AND session=?",
                     (profile, session)).fetchone() is not None


def loss_event(c, book, now=None):
    session = _day(now or datetime.now(UTC))
    day = _read_day(c, book, session)
    if day and day["blocked_at"]:
        at, reason = day["blocked_at"], day["reason"]
    else:
        account = c.execute("SELECT blocked_at FROM standing_account_days WHERE profile=? AND session=?",
                            (_profile(c, book), session)).fetchone()
        if not account:
            return None
        at, reason = account[0], ACCOUNT_REASON
    return {"kind": "daily_loss", "at": at, "actor": "system", "reason": reason, "reasons": [reason]}


def observe(c, run, now):
    """Called in the same write transaction as an admission/fill or by the risk supervisor."""
    from . import paper_automation as pa
    book, session = run["book"], _day(now)
    row = _read_day(c, book, session)
    if row is None:
        return "Waiting for a reliable session equity baseline."
    profile = _profile(c, book)
    if row["blocked_at"]:
        return row["reason"]
    if _account_blocked(c, profile, session):
        return ACCOUNT_REASON
    equity = _net_equity(c, book, now, row)
    if equity is None:
        return "Current portfolio equity is unavailable."
    baseline = Decimal(row["baseline"])
    peak = max(Decimal(row["peak"]), equity)
    drawdown = max(row["drawdown"], float((peak - equity) / peak) if peak > 0 else 0)
    _, configured = settings(c, run["id"])
    loss = Decimal(str(configured.get("daily_loss") or DAILY_LOSS[pa.risk_level(c, book)]))
    # Monotone durable latch. Stop, resume, deposit and replacement do not clear the current day's block.
    if equity <= baseline * (1 - loss):
        c.execute("""UPDATE standing_portfolio_days SET equity=?,peak=?,drawdown=?,blocked_at=?,reason=?
                     WHERE book=? AND session=?""",
                  (str(equity), str(peak), drawdown, stamp(now), LIMIT_REASON, book, session))
        _cancel_book(c, book, LIMIT_REASON)
        return LIMIT_REASON
    if equity != Decimal(row["equity"]) or drawdown != row["drawdown"]:
        c.execute("UPDATE standing_portfolio_days SET equity=?,peak=?,drawdown=? WHERE book=? AND session=?",
                  (str(equity), str(peak), drawdown, book, session))
    if not profile:
        return None
    account = c.execute("""SELECT d.* FROM paper_portfolios p JOIN standing_portfolio_days d ON d.book=p.id
                            WHERE p.profile_id=? AND d.session=?""", (profile, session)).fetchall()
    active = c.execute("""SELECT r.id,r.book FROM paper_portfolios p JOIN paper_automation_runs r ON r.book=p.id
                         WHERE p.profile_id=? AND r.enabled=1 AND r.replay_start IS NULL""", (profile,)).fetchall()
    limits = [Decimal(str(limit)) for member in active
              if (limit := settings(c, member["id"])[1].get("account_daily_loss"))]
    if limits and {member["book"] for member in active} - {member["book"] for member in account}:
        return "Account loss limit is waiting for all active portfolios to establish session equity."
    if limits and account:
        values = [_net_equity(c, member["book"], now, member) for member in account]
        if any(value is None for value in values):
            return "Account loss limit is waiting for synchronized portfolio equity."
        if sum(values) <= sum(Decimal(member["baseline"]) for member in account) * (1 - min(limits)):
            c.execute("INSERT OR IGNORE INTO standing_account_days VALUES (?,?,?)", (profile, session, stamp(now)))
            for member in account:
                _cancel_book(c, member["book"], ACCOUNT_REASON)
            return ACCOUNT_REASON
    return None


def entry_refusal(c, book, now, *, job=None):
    from . import paper_automation as pa
    refusal = pa.multi_fill_refusal(c, book, job)
    if refusal:
        return refusal
    if not armed(c):
        return None
    run = c.execute("SELECT * FROM paper_automation_runs WHERE book=? AND enabled=1 AND replay_start IS NULL",
                    (book,)).fetchone()
    if run is None:
        return None
    bounds = trading_bounds(now)
    if not bounds or not bounds[0] <= now < bounds[1]:
        return "Standing automation is waiting for the regular session."
    if job is not None:
        version = settings(c, run["id"])[0]
        if job["run_id"] != run["id"] or (job["settings_version"] or 1) != (version or 1):
            return "Automation settings changed before the order could fill."
    if not c.execute("SELECT 1 FROM standing_run_days WHERE run=? AND session=?",
                     (run["id"], _day(now))).fetchone():
        return "Standing automation is preparing the session."
    return observe(c, run, now)


def broker_cancel_due(c, book, now, *, cfg=None):
    from .paper_automation import entry_deadline

    bounds = trading_bounds(now)
    deadline = entry_deadline(cfg, now)
    if not bounds or not bounds[0] <= now < bounds[1] or (deadline and now >= deadline[0]):
        return True
    if not armed(c):
        return False
    session = _day(now)
    row = _read_day(c, book, session)
    return bool((row and row["blocked_at"]) or _account_blocked(c, _profile(c, book), session))


def _session_window(now, lead=PRE_OPEN_MINUTES):
    bounds = trading_bounds(now)
    if bounds and bounds[0] - timedelta(minutes=lead) <= now < bounds[1]:
        return bounds
    return None


def record_exit(connection, row, price, sold, now, review=True):
    """Book one sale at ``now``, its settlement time. ``review=False`` leaves the stop-out check to the caller."""
    entry = Decimal(row["entry_price"])
    scale = min(row["quantity"], sold) * (100 if row["instrument"] == "option" else 1)
    plan = json.loads(row["exit_plan"])
    stop = plan.get("stop_loss")
    planned_risk = (entry - Decimal(str(stop))) * scale if stop is not None else None
    ref = f"stock:{row['exit_order']}" if row["exit_order"] is not None else f"ticket:{row['exit_ref']}"
    if position := dict(row).get("id"):
        ref += f"|{position}"       # several fills of one position are one result for the stop-out breaker
    inserted = connection.execute("INSERT OR IGNORE INTO standing_exit_fills VALUES (?,?,?,?,?,?,?)",
                                  (ref, row["run"], row["entry_strategy"], stamp(now),
                                   str((Decimal(str(price)) - entry) * scale),
                                   str(planned_risk) if planned_risk and planned_risk > 0 else None,
                                   row["exit_reason"])).rowcount
    if inserted and position:
        # Lifetime result, kept on the position so the breaker never has to search older fills.
        [booked] = connection.execute("SELECT json_extract(sizing,'$.exit_realized') FROM automation_positions WHERE id=?",
                                      (position,)).fetchone() or [None]
        connection.execute("UPDATE automation_positions SET sizing=json_set(sizing,'$.exit_realized',?) WHERE id=?",
                           (str(Decimal(booked or 0) + (Decimal(str(price)) - entry) * scale), position))
    if review and inserted and row["exit_reason"] in STOP_EXITS:
        review_stops(connection, row["run"], row["entry_strategy"], now)


def review_stops(c, run, strategy, now, release=False):
    """Force a strategy out for today after two stop-outs in a row. ``release`` also lifts that again when a result that
    arrived late shows there were never two."""
    if not strategy or not trading_bounds(now):
        return
    if strategy_day(c, run, now).get(strategy, {}).get("forced_out"):
        c.execute("INSERT OR IGNORE INTO standing_forced_strategies VALUES (?,?,?,?)", (run, _day(now), strategy, stamp(now)))
    elif release:
        c.execute("DELETE FROM standing_forced_strategies WHERE run=? AND session=? AND strategy=?",
                  (run, _day(now), strategy))


def stop_out_refusal(c, run, strategies, now):
    """Why none of ``strategies`` may authorize an entry today, or None."""
    forced = forced_strategies(c, run, now).intersection(strategies)
    if not forced:
        return None
    day = strategy_day(c, run, now)
    waiting = sum(day.get(strategy, {}).get("unconfirmed", 0) for strategy in forced)
    text = "The authorizing strategy reached its session stop-out limit."
    return text if not waiting else (f"{text} The results of {waiting} stopped position(s) are unconfirmed, so they count "
                                     "as losses until Webull reports their prices.")


def forced_strategies(c, run, now):
    return {row[0] for row in c.execute(
        "SELECT strategy FROM standing_forced_strategies WHERE run=? AND session=?", (run, _day(now)),
    )}


STOP_EXITS = ("stop_loss", "hard_stop", "stop", "trailing_stop", "break_even_stop", "breakeven_stop")


def _lifetimes(c, positions):
    """{position: (finished, realized over its whole life or None, closed at)}, read by primary key only. A position is
    finished once it holds nothing and the result of every sale is known."""
    return {row["id"]: (row["status"] in ("closed", "cancelled") and not row["waiting"],
                        None if row["realized"] is None else Decimal(row["realized"]), row["closed_at"])
            for row in c.execute("""SELECT id, status, closed_at, json_extract(sizing,'$.exit_realized') AS realized,
                                    coalesce(json_extract(sizing,'$.exit_unpriced'),
                                             json_extract(sizing,'$.exit_uncertain')) IS NOT NULL AS waiting
                                    FROM automation_positions WHERE id IN (SELECT value FROM json_each(?))""",
                                 (json.dumps(sorted(positions)),))}


def strategy_day(c, run, now):
    """Today's result per strategy. A stop-out is a finished position that lost money over its whole life and left by a
    protective exit, whichever stop fired: an option trail starts above the hard stop, so losing options leave as
    ``trailing_stop``. A closed position that left by a stop and whose result is still unknown also counts, until its
    price arrives. Stop-outs count in the order the positions closed."""
    bounds = trading_bounds(now)
    if not bounds:
        return {}
    out = {}
    results = {}
    empty = {"exits": 0, "net": 0.0, "stop_streak": 0, "forced_out": False}
    rows = c.execute("""SELECT ref,strategy,at,realized,reason FROM standing_exit_fills
                        WHERE run=? AND at>=? AND at<=? ORDER BY at,rowid""",
                     (run, stamp(bounds[0]), stamp(now))).fetchall()
    known = _lifetimes(c, {row["ref"].rpartition("|")[2] for row in rows})
    for row in rows:
        if not row["strategy"]:
            continue
        score = out.setdefault(row["strategy"], dict(empty))
        score["exits"] += 1
        score["net"] += float(row["realized"])
        key = row["ref"].rpartition("|")[2]
        finished, lifetime, closed = known.get(key, (True, None, None))
        if finished:
            # One entry per position: its net result, the reason of its last sale and when it closed.
            positions = results.setdefault(row["strategy"], {})
            today = positions.pop(key, (0,))[0] + Decimal(row["realized"])
            positions[key] = (today, today if lifetime is None else lifetime, row["reason"], closed or row["at"])
    for row in c.execute(f"""SELECT id, entry_strategy, exit_reason, closed_at FROM automation_positions
                             WHERE run=? AND closed_at>=? AND closed_at<=? AND status='closed' AND entry_strategy IS NOT NULL
                             AND coalesce(json_extract(sizing,'$.exit_unpriced'),
                                          json_extract(sizing,'$.exit_uncertain')) IS NOT NULL
                             AND exit_reason IN ({",".join("?" * len(STOP_EXITS))}) ORDER BY closed_at,rowid""",
                         (run, stamp(bounds[0]), stamp(now), *STOP_EXITS)):
        score = out.setdefault(row["entry_strategy"], dict(empty))
        score["unconfirmed"] = score.get("unconfirmed", 0) + 1
        results.setdefault(row["entry_strategy"], {})[row["id"]] = (0, -1, row["exit_reason"], row["closed_at"])
    for strategy, positions in results.items():
        streak = longest = 0
        for _, net, reason, _ in sorted(positions.values(), key=lambda item: item[3]):
            streak = streak + 1 if net < 0 and reason in STOP_EXITS else 0
            longest = max(longest, streak)
        out[strategy].update(stop_streak=streak, forced_out=longest >= 2)
    return out


def _prepare(db_path, run, now, bounds):
    from . import paper_automation as pa
    session = _day(now)
    with pa._reader(db_path) as c:
        existing = c.execute("SELECT 1 FROM standing_run_days WHERE run=? AND session=?",
                             (run["id"], session)).fetchone()
        target_version = settings(c, run["id"])[0]
        run_cfg = dict(pa._settings(c, run["id"]) or {}, interval=run["interval"])
    if existing or pa.paused(run):
        return
    prior = min(bounds[0], now) - timedelta(hours=18)
    check = run_pause.feasibility(db_path, run["id"], now=now, since=prior)
    if check["outcome"] == "not_feasible":
        run_pause.pause(db_path, run["id"], now=now, actor="system", kind="auto_pause", result=check,
                        reason="Pre-open feasibility: " + " ".join(check["reasons"]))
        return
    prepared = []
    if run.get("selection") == "auto":
        from . import strategy_selection
        prepared = run_pause._reselect(db_path, run["id"], run_cfg, run["symbols"], now)
    with transaction(db_path) as c:
        latest = pa._run(c, run["id"])
        if (not latest["enabled"] or pa.paused(latest) or latest["resumed_at"] != run["resumed_at"]
                or settings(c, run["id"])[0] != target_version):
            return
        if not _ensure_day(c, run["book"], now):
            return
        version = settings(c, run["id"])[0] or record_version(c, run["id"], snapshot_settings(c, run["id"]), now)
        inserted = c.execute("INSERT OR IGNORE INTO standing_run_days VALUES (?,?,?,?,?,?,NULL)",
                  (run["id"], session, stamp(bounds[0]), stamp(bounds[1]), stamp(now), version)).rowcount
        if inserted:
            run_pause._reseed_stale(c, run["id"], run_pause._symbols(c, latest), run["interval"], bounds[0])
            for result, previous in prepared:
                current = strategy_selection.current(None, run["id"], result["symbol"], connection=c)
                if (current or {}).get("id") == (previous or {}).get("id"):
                    strategy_selection.insert(c, run["id"], result, trigger="schedule", previous=current,
                                              cycle_trigger="pre_open_seed")
    if prepared:
        strategy_selection.forget(run["id"])


def switch_policy(c, run, previous, result, now, trigger):
    """Protect healthy intraday sets and enforce dwell, switch budget and challenger evidence."""
    from . import strategy_selection as selection
    result = dict(result)
    active = (previous or {}).get("active") or []
    proposed = result.get("active") or []
    forced = forced_strategies(c, run, now)
    blocked = [item for item in active if item["strategy"] in forced]
    if blocked:
        keep = [item for item in active if item["strategy"] not in forced]
        return dict(result, active=keep, status="active" if keep else "awaiting_confirmation",
                    rationale="Strategy forced out after two consecutive stop-outs.", error="switch:forced_out")
    proposed = [item for item in proposed if item["strategy"] not in forced]
    result["active"] = proposed
    prev_h, prev_i = (previous or {}).get("horizon"), (previous or {}).get("interval")
    res_h, res_i = result.get("horizon"), result.get("interval")
    same_timeframe = (
        (prev_h is None or res_h is None or prev_h == res_h)
        and (prev_i is None or res_i is None or prev_i == res_i)
    )
    if not active or (selection._variants(active) == selection._variants(proposed) and same_timeframe):
        return result
    bounds = trading_bounds(now)
    session = _day(now)
    day = c.execute("SELECT prepared_at FROM standing_run_days WHERE run=? AND session=?",
                    (run, session)).fetchone()
    since = run_pause._parse(previous.get("since"))
    horizon = (previous or {}).get("horizon") or result.get("horizon")
    policy = settings(c, run)[1]
    swing_sessions = policy.get("swing_min_sessions", 3)
    session_dwell = policy.get("intraday_hold_to_close", True)
    relative_margin = policy.get("expectancy_margin", .10)
    fit_margin = policy.get("fit_margin", .10)
    reason = None
    if trigger != "pre_open":
        latest = {item["strategy"]: item for item in result.get("candidates", [])}
        incumbent_latest = latest if same_timeframe else {
            item["strategy"]: item for item in (previous.get("candidates") or [])
        }
        failed = [item for item in active if incumbent_latest.get(item["strategy"], {}).get("passed") is False
                  or (incumbent_latest.get(item["strategy"], {}).get("fit") is not None
                      and incumbent_latest[item["strategy"]]["fit"] < selection.FIT_FLOOR)]
        if not failed and trigger == "schedule":
            reason = "intraday confirmation"
        elif since and (horizon == "swing" and run_pause.session_opens(since, now) < swing_sessions
                        or horizon != "swing" and session_dwell and bounds and since >= bounds[0]):
            reason = "minimum active time"
        else:
            def evidence(member, pool):
                candidate = pool.get(member["strategy"], {})
                card = candidate.get("scorecard") or {}
                return card.get("expectancy"), candidate.get("fit")

            replaced = active if not same_timeframe else [item for item in active if item not in proposed]
            challengers = proposed if not same_timeframe else [item for item in proposed if item not in active]
            if replaced and challengers:
                incumbents = [evidence(item, incumbent_latest) for item in replaced]
                scores = [evidence(item, latest) for item in challengers]
                if (any(value is None for score in (*incumbents, *scores) for value in score)
                        or min(score[0] for score in scores) < max(score[0] + max(.01, abs(score[0]) * relative_margin)
                                                                 for score in incumbents)
                        or min(score[1] for score in scores) < max(score[1] for score in incumbents) + fit_margin):
                    reason = "challenger margin"
    if day and c.execute("""SELECT COUNT(*) FROM strategy_selections WHERE run=? AND symbol=? AND chosen_at>=?
                            AND changed=1 AND COALESCE(cycle_trigger,trigger) NOT IN ('pre_open_seed','start')""",
                         (run, result["symbol"], day[0])).fetchone()[0] >= policy.get("max_daily_switches", 2):
        reason = "daily switch limit"
    if reason:
        kept_horizon = prev_h if prev_h is not None else res_h
        kept_interval = prev_i if prev_i is not None else res_i
        kept = dict(result, active=active, status=previous["status"], source=previous["source"],
                    horizon=kept_horizon, interval=kept_interval,
                    rationale=f"Switch blocked: {reason}.", error=f"switch:{reason}")
        if "revision" in kept:
            kept["revision"] = selection.evidence_revision(c, result["symbol"], kept_horizon)
        return kept
    return result


def _metrics(c, run, day):
    budget = _read_day(c, run["book"], day["session"])
    if not budget:
        return {}
    closed = c.execute("""SELECT realized,risk,strategy FROM standing_exit_fills WHERE run=? AND at>=? AND at<=?""",
                       (run["id"], day["opened"], day["closed"])).fetchall()
    pnl = [Decimal(row["realized"]) for row in closed]
    returns_r = [float(Decimal(row["realized"]) / Decimal(row["risk"])) for row in closed if row["risk"]]
    realized = sum(pnl, Decimal(0))
    baseline = Decimal(budget["baseline"])
    net = Decimal(budget["equity"]) - baseline
    switches = [dict(row) for row in c.execute("""SELECT symbol,chosen_at,
               COALESCE(cycle_trigger,trigger) AS trigger, rationale,changed
               FROM strategy_selections WHERE run=? AND chosen_at>=? AND chosen_at<=? AND (changed OR error LIKE 'switch:%')
               ORDER BY chosen_at DESC LIMIT 200""", (run["id"], day["prepared_at"], day["closed"]))]
    count = c.execute("""SELECT COUNT(*) FROM paper_automation_jobs WHERE run_id=? AND cutoff>=? AND cutoff<=?
                         AND status IN ('no_order','skipped')""", (run["id"], day["opened"], day["closed"])).fetchone()[0]
    wins = sum(value > 0 for value in pnl)
    strategies = {}
    for row in c.execute("""SELECT symbol,active_json,since FROM strategy_selections
        WHERE run=? AND chosen_at>=? AND chosen_at<=? ORDER BY chosen_at,rowid LIMIT 300""",
        (run["id"], day["prepared_at"], day["closed"])):
        strategies[row["symbol"]] = {"active": [item["strategy"] for item in json.loads(row["active_json"])],
                                     "since": row["since"]}
    by_strategy = {}
    for row in closed:
        if row["strategy"]:
            item = by_strategy.setdefault(row["strategy"], {"realized": 0.0, "exits": 0})
            item["realized"] += float(row["realized"])
            item["exits"] += 1
    from .automation_engine import _completed_minutes
    opened = datetime.fromisoformat(day["opened"])
    observed = min(datetime.now(UTC), datetime.fromisoformat(day["closed"]))
    spy = _completed_minutes(c, "SPY", opened, observed)
    spy_return = None
    if len(spy) > 1:
        start, end = spy[0]["candle"]["open"], spy[-1]["candle"]["close"]
        if start:
            spy_return = (end / start - 1) * 100
    return {"net_pnl": float(net), "return_pct": float(net / baseline * 100), "realized_pnl": float(realized),
            "unrealized_change": float(net - realized), "fees": None, "trades": len(pnl), "wins": wins,
            "losses": sum(value < 0 for value in pnl), "win_rate": wins / len(pnl) if pnl else None,
            "gross_profit": float(sum(value for value in pnl if value > 0)),
            "gross_loss": -float(sum(value for value in pnl if value < 0)),
            "max_drawdown": budget["drawdown"], "gate_rejections": count, "switches": switches,
            "strategies": strategies, "by_strategy": by_strategy, "spy_return_pct": spy_return,
            "r_sum": sum(returns_r), "r_trades": len(returns_r),
            "loss_limit_hit": budget["blocked_at"] or _account_blocked(c, _profile(c, run["book"]), day["session"]),
            "basis": "Portfolio equity excluding local contributions; realized counts settled automation exit fills."}


def checkpoint(db_path, now=None):
    from . import paper_automation as pa
    from .automation_engine import active_runs
    now = now or datetime.now(UTC)
    if _session_window(now, 60):
        for run in active_runs(db_path, include_paused=True):
            try:
                with pa._reader(db_path) as c:
                    lead = settings(c, run["id"])[1].get("pre_open_minutes", PRE_OPEN_MINUTES)
                bounds = _session_window(now, lead)
                if not bounds:
                    continue
                if not pa.paused(run):
                    _prepare(db_path, run, now, bounds)
                with venues.entry_dispatch_lock(db_path, run["book"]), transaction(db_path) as c:
                    latest = pa._run(c, run["id"])
                    if latest["enabled"]:
                        # Paused runs still carry exposure and contribute to the account loss limit.
                        if pa.paused(latest):
                            _ensure_day(c, latest["book"], now)
                        observe(c, latest, now)
            except Exception:
                log.exception("Standing automation session check failed")
    with pa._reader(db_path) as c:
        due = c.execute("""SELECT run, session FROM standing_run_days WHERE metrics IS NULL
                           AND closed<=? ORDER BY closed LIMIT 30""", (stamp(now - timedelta(minutes=1)),)).fetchall()
    for run_id, session in due:
        with pa._reader(db_path) as c:
            run = pa._run(c, run_id)
            day = c.execute("SELECT * FROM standing_run_days WHERE run=? AND session=?", (run_id, session)).fetchone()
            data = _metrics(c, run, day)
        with transaction(db_path) as c:
            c.execute("UPDATE standing_run_days SET metrics=? WHERE run=? AND session=? AND metrics IS NULL",
                      (json.dumps(data), run_id, session))


async def supervise(db_path):
    while True:
        work = asyncio.create_task(asyncio.to_thread(checkpoint, db_path))
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            with suppress(Exception):
                await work
            raise
        except Exception:
            log.exception("Standing automation daily checkpoint failed")
        await asyncio.sleep(10)


def history(c, run, now=None):
    now = now or datetime.now(UTC)
    rows = c.execute("""SELECT * FROM standing_run_days WHERE run=? ORDER BY session DESC LIMIT 252""",
                     (run["id"],)).fetchall()
    days = [dict(session=row["session"], settings_version=row["version"],
                 metrics=json.loads(row["metrics"]) if row["metrics"] else
                 _metrics(c, run, row) if row["session"] == _day(now) else {},
                 final=row["metrics"] is not None) for row in rows]
    final = [record["metrics"] for record in days if record["final"] and record["metrics"]]
    return {"days": days, "track_record": track_record(final)}


def track_record(final):
    """Run totals from finalized day metrics, newest first (also read by the performance journal)."""
    returns = [day["return_pct"] for day in final]
    mean = sum(returns) / len(returns) if returns else 0
    volatility = pstdev(returns) if returns else 0
    downside = math.sqrt(sum(min(value, 0) ** 2 for value in returns) / len(returns)) if returns else 0
    loss = sum(day["gross_loss"] for day in final)
    r_trades = sum(day["r_trades"] for day in final)
    equity = peak = 1.0
    drawdown = max((day["max_drawdown"] for day in final), default=0)
    for change in reversed(returns):
        equity *= 1 + change / 100
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
    return {"days": len(final),
            "net_pnl": sum(day["net_pnl"] for day in final),
            "max_drawdown": drawdown,
            "profit_factor": sum(day["gross_profit"] for day in final) / loss if loss else None,
            "expectancy_r": sum(day["r_sum"] for day in final) / r_trades if r_trades else None,
            "cost_drag_pct": None,
            "sharpe": mean / volatility * math.sqrt(252) if volatility else None,
            "sortino": mean / downside * math.sqrt(252) if downside else None}
