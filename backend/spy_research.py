"""Frozen Multi-Sleeve comparisons. Only a local research batch creates evidence.

The UI can inspect the results and select a Lab experiment. No request accepts
scorecards, simulated returns, model verdicts or promotion flags from the client.
"""
from __future__ import annotations

import asyncio
import logging
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from .timeframes import EASTERN
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from . import benchmark, recommend, scorecard, sim_lab, sweep, universe
from .history import _midnight_et_ms
from .paper import transaction
from .tax import after_tax

router = APIRouter(prefix="/api/spy", tags=["performance"])
VARIANTS = ("control", "A", "B", "C", "D")


def _fingerprint():
    """Tie historical evidence to the strategy and simulation code at launch."""
    h = hashlib.sha256()
    for name in ("multi_sleeve", "risk", "exits", "costs", "sim_lab", "sim_lab_book", "sim_lab_metrics",
                 "sim_lab_signals", "arena_runner", "shadow_arena", "spy_research", "benchmark",
                 "corporate_actions", "universe", "indicators", "signal_core", "event_calendar",
                 "ticker_ranking", "timeframes", "scorecard", "tax", "sweep", "recommend",
                 "backtest", "news_store", "horizons", "corporate_action_sources", "sim_lab_ai"):
        h.update(Path(__file__).with_name(name + ".py").read_bytes())
    return h.hexdigest()


_BUILD = _fingerprint()


def fingerprint():
    return _BUILD


def matrix(end):
    """Choose the comparison set before looking at any outcomes."""
    metals = {"GLD", "SLV", "GDX", "NEM", "GOLD", "AEM", "B", "WPM", "PAAS"}
    for scenario, equity, overrides in (
        ("screen", 25000, {}), ("early", 25000, {}), ("small", 5000, {}), ("large", 100000, {}),
        ("friction", 25000, {"cost_multiplier": 2}), ("delay", 25000, {"delay_bars": 1}),
        ("without_metals", 25000, {}),
    ):
        for variant in VARIANTS:
            symbols = [s for s in universe.CURATED_SYMBOLS if scenario != "without_metals" or s not in metals]
            spec = dict(engine="multi_sleeve", interval="1d", granularity="continuous", symbols=symbols,
                        start_date="2017-01-03" if scenario == "early" else "2020-01-02",
                        end_date="2019-12-31" if scenario == "early" else end,
                        ai_mode="none", starting_equity=equity, workers=1,
                        config=dict(variant=variant, risk_level="aggressive", risk_pct=.015,
                                    max_positions=5, max_position_pct=.60 if variant == "D" else .20, **overrides))
            yield scenario, variant, spec


def stored_data(db_path, profile, end):
    """One fingerprint of every candle, corporate action and news verdict that a batch can read.

    Freezing fixes the code and the settings only. The workstation keeps syncing while a batch runs.
    """
    specs = [spec for _, _, spec in matrix(end)]
    symbols = sorted(set().union(*(sim_lab.references(spec) for spec in specs)))
    windows = sorted({(date.fromisoformat(spec["start_date"]), date.fromisoformat(spec["end_date"])) for spec in specs})
    start, last = windows[0][0], date.fromisoformat(end)
    warmup = sim_lab._warmup_start(start, "1d")
    h = hashlib.sha256()
    with sim_lab._reader(db_path) as conn:
        # Stop at the last session. No trial uses a later candle, and today's can still arrive.
        for row in conn.execute(f"""SELECT symbol,ts_ms,open,high,low,close,volume FROM history_bars
                WHERE interval='1d' AND source='schwab' AND session='regular' AND ts_ms>=? AND ts_ms<?
                AND symbol IN ({",".join("?" * len(symbols))}) ORDER BY symbol,ts_ms""",
                (_midnight_et_ms(warmup) - 86_400_000, _midnight_et_ms(last + timedelta(days=1)), *symbols)):
            h.update(repr(tuple(row)).encode())
    # Their warnings depend on the window. One combined window can hide a change that only the shorter one sees.
    actions = [sim_lab._load_actions(db_path, symbols, sim_lab._warmup_start(first, "1d"), final,
                                     profile_id=profile, interval="1d") for first, final in windows]
    news = sim_lab._load_news(db_path, symbols, start, last)
    h.update(json.dumps([actions, news], sort_keys=True, default=str).encode())
    return h.hexdigest()


def freeze(db_path, profile, end):
    batch = uuid4().hex
    now = datetime.now(UTC)
    if not date(2020, 1, 2) <= date.fromisoformat(end) < now.astimezone(EASTERN).date():
        raise ValueError("The last historical session must precede the freeze day in New York.")
    frozen = now.isoformat()
    rows = [(uuid4().hex, str(profile), batch, variant, scenario, frozen, fingerprint(),
             json.dumps(spec, sort_keys=True)) for scenario, variant, spec in matrix(end)]
    with transaction(db_path) as conn:
        conn.executemany("""INSERT INTO spy_trials
          (id,profile_id,batch,variant,scenario,frozen_at,fingerprint,spec) VALUES (?,?,?,?,?,?,?,?)""", rows)
    return batch


def run_trial(db_path, trial):
    with sim_lab._reader(db_path) as conn:
        row = conn.execute("SELECT * FROM spy_trials WHERE id=?", (trial,)).fetchone()
        if not row or row["fingerprint"] != fingerprint():
            raise ValueError("Missing trial or changed strategy code. Freeze a new comparison.")
        if row["results"]:
            return json.loads(row["results"])
        count = conn.execute("SELECT count(*) FROM spy_trials").fetchone()[0]
        end, = conn.execute("SELECT max(json_extract(spec,'$.end_date')) FROM spy_trials WHERE batch=?",
                            (row["batch"],)).fetchone()
    spec = json.loads(row["spec"])
    inputs = stored_data(db_path, row["profile_id"], end)
    label = f"SPY · {row['variant']} · {row['scenario']}"
    result = sim_lab.start_experiment(db_path, profile_id=row["profile_id"], name=label, synchronous=True, **spec)
    if result["status"] != "completed" or len(result["runs"]) != 1:
        raise ValueError(result.get("error") or f"Invalid result for {label}")
    run_id = result["runs"][0]["id"]
    if stored_data(db_path, row["profile_id"], end) != inputs:
        inputs = None
    with sim_lab._reader(db_path) as conn:
        metrics = json.loads(conn.execute("SELECT metrics_json FROM sim_runs WHERE id=?", (run_id,)).fetchone()[0])
        # All partial exits belong to the original entry, including the closing lot.
        pnl = [float(r[0]) for r in conn.execute("""SELECT sum(realized_pnl) FROM sim_trades WHERE run_id=?
                    GROUP BY symbol,entry_time ORDER BY min(id)""", (run_id,))]
    summary = dict(experiment_id=result["id"], starting_equity=spec["starting_equity"], benchmark=metrics["benchmark"], net=metrics["net_pnl"],
                   pf=metrics["profit_factor"], trades=metrics["total_trades"], costs=metrics["total_costs"],
                   drawdown=metrics["max_drawdown_pct"], inputs=inputs, testing=sweep.multiple_testing(pnl, count))
    with transaction(db_path) as conn:
        conn.execute("UPDATE spy_trials SET run_id=?,results=? WHERE id=? AND results IS NULL",
                     (run_id, json.dumps(summary, allow_nan=False), trial))
    return summary


def strategy_checks(summary, gate, rate, trials):
    annual = summary["benchmark"].get("annual", [])
    inputs = dict(net_pnl=summary["net"], net_pnl_after_tax=after_tax([summary["net"]], rate)["after_tax"],
                  max_drawdown_pct=summary["drawdown"], profit_factor=summary["pf"], trades=summary["trades"],
                  folds_total=len(annual), folds_positive=sum(r["return_pct"] > 0 for r in annual))
    checks = {}
    for limits in (gate, scorecard.DEFAULT_GATE):
        for item in scorecard.evaluate_checks(inputs, limits):
            key = item["name"]
            checks[key] = checks.get(key, True) and item["ok"]
    t = summary["testing"].get("t_stat")
    checks["multiple_testing"] = t is not None and t > sweep.expected_max_z(trials)
    b = summary["benchmark"]
    checks["risk_matched_spy"] = b.get("risk_matched_return_pct") is not None and b["return_pct"] > b["risk_matched_return_pct"]
    return checks


def historical(db_path, profile, batch=None):
    gate, rate = recommend.get_gate(db_path)
    with sim_lab._reader(db_path) as c:
        if batch is None:
            newest = c.execute("SELECT batch FROM spy_trials WHERE profile_id=? ORDER BY frozen_at DESC LIMIT 1",
                               (profile,)).fetchone()
            if not newest:
                return []
            batch = newest[0]
        trials = c.execute("SELECT count(*) FROM spy_trials").fetchone()[0]
        rows = c.execute("""SELECT variant,scenario,frozen_at,fingerprint,run_id,results FROM spy_trials
                         WHERE profile_id=? AND batch=? ORDER BY rowid""", (profile, batch)).fetchall()
    out = []
    finished = [(row, json.loads(row["results"])) for row in rows if row["run_id"] and row["results"]]
    # Scenarios are compared with each other, so the whole batch needs one state of the stored data.
    seen = {data.get("inputs") for _, data in finished}
    matched = len(seen) == 1 and None not in seen
    for row, data in finished:
        b = data["benchmark"]
        data["checks"] = strategy_checks(data, gate, rate, trials)
        data.update(variant=row["variant"], scenario=row["scenario"], frozen_at=row["frozen_at"],
                    current_code=row["fingerprint"] == fingerprint(), matched_inputs=matched, trials=trials)
        b.pop("rolling", None)
        if not matched:
            b["blockers"].insert(0, "Stored data changed or was not recorded during this batch.")
        b["blockers"] = b["blockers"][:5]
        out.append(data)
    return out


def overview(db_path, profile):
    historical_rows = historical(db_path, profile)
    arena = forward_report(db_path, profile)
    research = {r["variant"]: r for r in historical_rows if r["scenario"] == "screen"}
    expected = {(scenario, variant) for scenario, variant, _ in matrix("")}
    complete = {(r["scenario"], r["variant"]) for r in historical_rows
                if r["current_code"] and r["matched_inputs"]} == expected
    for row in arena.get("books", []):
        base = research.get(row["variant"])
        matches = bool(base and base["current_code"] and arena.get("current_code") and
                       base["frozen_at"] <= arena["started_at"] and
                       base["benchmark"].get("end_date", "9999") < arena["started_at"][:10] and
                       row["variant"] in ("A", "B", "C"))
        checks = dict(base["checks"]) if base else {}
        checks["complete_batch"] = complete
        checks["evidence"] = not any(r["benchmark"]["blockers"] for r in historical_rows
                                     if r["variant"] == row["variant"])
        # Check sensitivity without imposing a five-year hurdle on the shorter early period.
        for test in historical_rows:
            if test["variant"] == row["variant"] and test["scenario"] in ("friction", "delay", "early"):
                b = test["benchmark"]
                checks[test["scenario"]] = bool(not b["blockers"] and test["net"] > 0 and
                                                b["checks"].get("drawdown"))
        # Recheck at fixed quarterly milestones after the first half-year.
        sessions = row["benchmark"].get("sessions", 0)
        checks["scheduled_review"] = (sessions >= benchmark.MIN_FORWARD
                                      and (sessions - benchmark.MIN_FORWARD) % 63 == 0
                                      and row["benchmark"].get("end_date") not in arena.get("incomplete_sessions", {}))
        checks["arena"] = row.get("passed_arena") is True
        row["review"] = benchmark.review(base["benchmark"] if base else {}, row["benchmark"],
                                         strategy_checks=checks, matched_version=matches)
    return dict(history=historical_rows, arena=arena, automatic_promotion=False,
                complete=complete, expected_trials=len(expected))


def forward_report(db_path, profile):
    # Only a single stored point on the interactive path.
    from .arena_runner import allowed_gaps, confirmed_gaps, limitation, open_errors
    with sim_lab._reader(db_path) as c:
        row = c.execute("""SELECT a.status, a.started_at, f.fingerprint,
                       (SELECT count(*) FROM spy_forward WHERE profile_id=f.profile_id) AS attempts, m.health, m.detail, m.progress_json,
                       (SELECT payload FROM spy_daily d WHERE d.experiment_id=f.experiment_id
                        ORDER BY session DESC LIMIT 1) AS payload
                       FROM spy_forward f JOIN arena_experiments a ON f.experiment_id=a.id
                       JOIN arena_comparisons m ON m.experiment_id=f.experiment_id
                       WHERE f.profile_id=? ORDER BY f.rowid DESC LIMIT 1""", (profile,)).fetchone()
    if not row:
        return {}
    progress = json.loads(row["progress_json"])
    books = json.loads(row["payload"]) if row["payload"] else []
    # Until the background report catches up with verified closes, never
    # present an earlier successful session as the current review decision.
    verified = (row["health"] in ("closed", "monitoring") and not progress.get("incomplete")
                and not progress.get("pending_actions") and not open_errors(progress)
                and bool(progress.get("last_close")) and bool(books) and
                all(book["benchmark"].get("end_date") == progress["last_close"]
                    and book["benchmark"].get("sessions") == progress.get("valid") for book in books))
    if not verified:
        for book in books:
            book["passed_arena"] = False
    return dict(books=books, verified=verified,
                attempts=row["attempts"], started_at=row["started_at"], status=row["status"], health=row["health"], detail=row["detail"],
                limitation=limitation(progress), valid_sessions=progress.get("valid", 0),
                incomplete_sessions=confirmed_gaps(progress), allowed_incomplete=allowed_gaps(progress.get("valid", 0)),
                current_code=row["fingerprint"] == fingerprint() and row["status"] == "running")


def _compute_forward(db_path, profile):
    from . import shadow_arena
    with sim_lab._reader(db_path) as c:
        match = c.execute("""SELECT experiment_id,fingerprint FROM spy_forward WHERE profile_id=?
                             ORDER BY rowid DESC LIMIT 1""", (profile,)).fetchone()
    if not match:
        return {}
    report = shadow_arena.build_arena_report(db_path, match["experiment_id"])
    exp = report["experiment"]
    books = []
    for item in (report["champion"], *report["challengers"]):
        b = item.get("benchmark") or {}
        b.pop("rolling", None)
        books.append(dict(variant=item["config"].get("variant", "control"), benchmark=b,
                          passed_arena=item.get("promotion", {}).get("recommendation") == "ready_for_human_review"))
    session = max((b["benchmark"].get("end_date") or "" for b in books), default="")
    payload = json.dumps(books, allow_nan=False)
    with transaction(db_path) as c:
        c.execute("""INSERT INTO spy_daily VALUES (?,?,?) ON CONFLICT(experiment_id,session)
                     DO UPDATE SET payload=excluded.payload WHERE payload<>excluded.payload""",
                  (match["experiment_id"], session, payload))


def digest_books(connection, session, profile):
    return [dict(variant=r["variant"],sessions=b.get("sessions",0),strategy=b.get("return_pct"),
                 spy=b.get("spy_return_pct"),issues=len(b.get("blockers",[])))
            for (payload,) in connection.execute("""SELECT d.payload FROM spy_daily d
                       JOIN spy_forward f ON f.experiment_id=d.experiment_id
                       WHERE d.session=? AND f.profile_id=? ORDER BY d.experiment_id""", (session, profile))
            for r in json.loads(payload) for b in [r["benchmark"]] if b.get("end_date")==session]


def refresh(db_path):
    with sim_lab._reader(db_path) as c:
        profiles = [p for p, in c.execute("""SELECT DISTINCT profile_id FROM spy_forward f
                     WHERE EXISTS (SELECT 1 FROM arena_experiments a WHERE a.id=f.experiment_id AND a.status='running')""")]
    for profile in profiles:
        _compute_forward(db_path, profile)


async def run(db_path):
    while True:
        try:
            await asyncio.to_thread(refresh, db_path)
        except Exception:
            logging.getLogger(__name__).exception("Could not refresh stored benchmark report")
        await asyncio.sleep(300)


def launch_forward(db_path, profile):
    from . import arena_runner
    eid = arena_runner.start_comparison(db_path, profile, list(universe.CURATED_SYMBOLS), initial_cash=25000)
    with transaction(db_path) as c:
        c.execute("INSERT OR IGNORE INTO spy_forward(experiment_id,profile_id,fingerprint) VALUES (?,?,?)",
                  (eid, profile, fingerprint()))
    _compute_forward(db_path, profile)
    return eid


@router.get("/overview")
def read_overview(request: Request, response: Response, profile_id: UUID):
    from .sim_lab_routes import _local_paper, _guard_profile
    _local_paper(request, response)
    _guard_profile(request, str(profile_id))
    db_path = request.app.state.feed.db_path
    with sim_lab._reader(db_path) as conn:
        if not conn.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (str(profile_id),)).fetchone():
            raise HTTPException(404, "Unknown profile.")
    return overview(db_path, str(profile_id))
