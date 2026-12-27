"""Wave 7 strategy recommendations: stored walk-forward scorecards, the owner's pass bar and refresh jobs.

Storage (schema v7, backend/database.py):
* ``strategy_sweeps``      one row per finished sweep (horizons, symbols, pass bar and tax used, summary).
* ``strategy_scorecards``  the LATEST scorecard per (symbol, horizon, interval, strategy): the full scorecard
                           JSON plus the compact out-of-sample inputs needed to re-score it.
* ``strategy_gate_settings`` the single-row pass bar and tax rate the owner chose.

Re-scoring on read: every stored scorecard is re-checked against the CURRENT pass bar and tax rate when it is
read, so editing either takes effect instantly without a new sweep. The flat tax is a function of the period's
net P&L only (tax = rate x max(0, net)), and the metrics keep the exact out-of-sample net, so tax re-scoring is
exact; the gate checks are recomputed with scorecard.evaluate_checks (nothing is weakened). When a sweep exposes
per-trade OOS P&L (``detail["oos_pnls"]``) a bounded copy is stored and used for the tax figure instead.

Refresh jobs: one in-memory registry, at most one running refresh at a time (a second request gets the running
job id back). The sweep runs as a background asyncio task through sweep.run_sweep_async (its CPU loop runs in a
process of its own, at low priority); it reads the local history cache only unless the request explicitly asks for ``fetch``, which
spends Schwab price-history API calls and is logged (price history is Schwab only). Nothing here calls a model.

Costs: every entry carries ``cost_profile`` (the half-spread and slippage the scorecard's backtest charged, its
source and measurement time; None for scorecards stored before cost profiles existed) and ``data_depth``.
Benchmark: entries carry the scorecard's ``benchmark`` (buy-and-hold over the same OOS period; information only,
never part of ``passed`` or the ranking). Its after-tax fields are recomputed with the current tax rate on read;
older scorecards have ``benchmark`` None.
Evidence: ``passed`` is the owner's base pass bar only. ``auto_eligible`` (the full bar: what automatic selection may
activate and what a fixed-strategy run may start without an acknowledgement) also needs a positive deflated t over
every configuration ever searched for the symbol (symbol_trials), a net result above risk-matched SPY
(``spy_benchmark``) and a test under the current simulation rules (``engine_rules``, sweep.ENGINE_RULES). The deflation compares t with the best expected from that many random configurations; it is not
significance at a stated error rate. A card that only passes the base bar is labeled WEAK: it stays listed and the owner
can still confirm or acknowledge it. Cards stored before these fields need a new refresh.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

from . import horizons as horizon_mod, universe
from .database import BUSY_TIMEOUT_MS
from .scorecard import DEFAULT_GATE, GateConfig, evaluate_checks, finalize_benchmark, merge_gate
from .backtest import DEFAULT_LTCG_SCENARIO_RATE, tax_scenarios
from .signal_core import STRATEGY_ALIASES, live_strategy_name, resolve_strategy, strategy_label, validated_params
from .tax import DEFAULT_TAX_RATE, after_tax, validate_rate

log = logging.getLogger(__name__)

DEFAULT_MAX_AGE = timedelta(days=7)
LIVE_MAX_AGE = timedelta(days=7)     # older evidence or test data never authorizes a live order (qualified)
MAX_FAILING = 5
MAX_STORED_PNLS = 5_000            # per-trade OOS P&L values kept per scorecard (bounded)
MAX_STORED_FOLDS = 64
MAX_REFRESH_SYMBOLS = universe.MAX_RUN_SYMBOLS
MAX_JOBS = 20
SYMBOL_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9.\-]{0,15}$")
FAIL_NOTE_PREFIX = "Did not pass the bar:"
ELIGIBLE, WEAK, FAILS = "passes", "passes base bar only", "fails"


class GateError(ValueError):
    """Invalid pass-bar or tax input (reported as HTTP 422)."""


# --------------------------------------------------------------------------- database helpers

@contextmanager
def _connect(db_path, *, write: bool = False):
    connection = sqlite3.connect(Path(db_path), timeout=BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    with closing(connection):
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if write:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        else:
            yield connection


def _missing_table(error: sqlite3.OperationalError) -> bool:
    return "no such table" in str(error).lower()


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


# --------------------------------------------------------------------------- gate settings

def defaults_payload() -> dict:
    return {**DEFAULT_GATE.to_dict(), "tax_rate": DEFAULT_TAX_RATE}


def get_gate(db_path) -> tuple[GateConfig, float]:
    """The stored pass bar and tax rate, or the defaults when nothing was saved."""
    with _connect(db_path) as connection:
        return _stored_gate(connection)


def _stored_gate(connection) -> tuple[GateConfig, float]:
    try:
        row = connection.execute("SELECT pass_bar, tax_rate FROM strategy_gate_settings WHERE id = 1").fetchone()
    except sqlite3.OperationalError as error:
        if _missing_table(error):
            return DEFAULT_GATE, DEFAULT_TAX_RATE
        raise
    if row is None:
        return DEFAULT_GATE, DEFAULT_TAX_RATE
    try:
        return merge_gate(json.loads(row[0])), validate_rate(row[1])
    except (ValueError, TypeError):
        log.warning("Stored strategy gate is invalid; using the defaults.")
        return DEFAULT_GATE, DEFAULT_TAX_RATE


def gate_settings_payload(gate: GateConfig, tax_rate: float) -> dict:
    """Shape of GET/PUT /api/strategy-gate."""
    from .scorecard import GATE_BOUNDS
    from .tax import MAX_TAX_RATE, MIN_TAX_RATE
    bounds = {name: {"type": kind, "min": low, "max": high} for name, (kind, low, high) in GATE_BOUNDS.items()}
    bounds["tax_rate"] = {"type": "float", "min": MIN_TAX_RATE, "max": MAX_TAX_RATE}
    return {"pass_bar": gate.to_dict(), "tax_rate": tax_rate, "defaults": defaults_payload(), "bounds": bounds}


def parse_gate_update(body, current: GateConfig = DEFAULT_GATE,
                      current_tax: float = DEFAULT_TAX_RATE) -> tuple[GateConfig, float]:
    """Validate a PUT body: {"pass_bar": {...}, "tax_rate": x} and/or the gate fields at the top level.

    Missing fields keep their current value; unknown or out-of-bounds values raise GateError (never clamped)."""
    if not isinstance(body, dict):
        raise GateError("The pass bar must be a JSON object.")
    gate_fields = set(DEFAULT_GATE.to_dict())
    unknown = sorted(set(body) - gate_fields - {"pass_bar", "tax_rate"})
    if unknown:
        raise GateError(f"Unknown field(s): {', '.join(unknown)}.")
    nested = body.get("pass_bar", {})
    if nested is None:
        nested = {}
    if not isinstance(nested, dict):
        raise GateError("pass_bar must be an object.")
    flat = {key: body[key] for key in gate_fields & set(body)}
    clash = sorted(set(flat) & set(nested))
    if clash:
        raise GateError(f"Give {', '.join(clash)} once, either in pass_bar or at the top level.")
    try:
        gate = merge_gate({**nested, **flat}, current)
        tax_rate = validate_rate(body["tax_rate"]) if body.get("tax_rate") is not None else current_tax
    except ValueError as error:
        raise GateError(str(error)) from None
    return gate, tax_rate


def set_gate(db_path, body, now: datetime | None = None) -> dict:
    """Apply a validated update to the stored pass bar and return the new GET payload."""
    current, current_tax = get_gate(db_path)
    gate, tax_rate = parse_gate_update(body, current, current_tax)
    with _connect(db_path, write=True) as connection:
        connection.execute(
            """INSERT INTO strategy_gate_settings (id, pass_bar, tax_rate, updated_at) VALUES (1, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET pass_bar = excluded.pass_bar, tax_rate = excluded.tax_rate,
               updated_at = excluded.updated_at""",
            (json.dumps(gate.to_dict()), tax_rate, _iso(_now(now))))
    return gate_settings_payload(gate, tax_rate)


# --------------------------------------------------------------------------- re-scoring

def rescore(card: dict, gate: GateConfig, tax_rate: float, *, oos_pnls: list | None = None) -> dict:
    """``card`` re-checked against ``gate`` and ``tax_rate`` (a new dict; the stored one is untouched).

    The tax is recomputed from the exact OOS net (or the stored per-trade P&L when it is complete), then the five
    checks are re-evaluated with scorecard.evaluate_checks."""
    tax_rate = validate_rate(tax_rate)
    metrics = dict(card.get("metrics") or {})
    trades = int(metrics.get("trades") or 0)
    pnls = oos_pnls if oos_pnls and len(oos_pnls) == trades else [float(metrics.get("net_pnl") or 0.0)]
    taxed = after_tax(pnls, tax_rate)
    metrics.update(net_pnl=taxed["net"], tax=taxed["tax"], net_pnl_after_tax=taxed["after_tax"])
    ltcg_rate = (metrics.get("tax_scenarios") or {}).get("ltcg", {}).get("rate", DEFAULT_LTCG_SCENARIO_RATE)
    metrics["tax_scenarios"] = tax_scenarios(taxed["net"], tax_rate, ltcg_rate)
    for key in ("folds_total", "folds_positive", "trades"):
        metrics[key] = int(metrics.get(key) or 0)
    if metrics.get("max_drawdown_pct") is None:
        metrics["max_drawdown_pct"] = 0.0
    checks = evaluate_checks(metrics, gate)
    passed = all(check["ok"] for check in checks)
    notes = [note for note in card.get("notes") or [] if not str(note).startswith(FAIL_NOTE_PREFIX)]
    if not passed:
        notes.append(f"{FAIL_NOTE_PREFIX} " + ", ".join(c["name"] for c in checks if not c["ok"]) + ".")
    benchmark = card.get("benchmark")
    if isinstance(benchmark, dict) and benchmark.get("buy_hold_net_pnl") is not None \
            and benchmark.get("starting_equity"):
        benchmark = finalize_benchmark(benchmark, symbol=card.get("symbol", ""), horizon=card.get("horizon", ""),
                                       strategy_net_after_tax=metrics["net_pnl_after_tax"],
                                       starting_equity=float(benchmark["starting_equity"]), tax_rate=tax_rate)
    out = {**card, "metrics": metrics, "checks": checks, "passed": passed, "gate": gate.to_dict(),
           "tax_rate": tax_rate, "notes": notes, "benchmark": benchmark}
    cash = out.get("cash_benchmark") or {}
    if cash.get("net_pnl") is not None:
        earned = cash["net_pnl"]
        out["cash_benchmark"] = dict(cash, ordinary_income={"rate": tax_rate, **after_tax([earned], tax_rate)},
                                     strategy_pre_tax_net_pnl=taxed["net"], beats=taxed["net"] > earned)
    spy = out.get("spy_benchmark") or {}
    if spy.get("net_pnl") is not None:
        out["spy_benchmark"] = dict(spy, tax_scenarios=tax_scenarios(spy["net_pnl"], tax_rate, ltcg_rate))
    return out


def _expectancy(card: dict) -> float | None:
    metrics = card["metrics"]
    return metrics["net_pnl_after_tax"] / metrics["trades"] if metrics.get("trades") else None


def _fold_fraction(card: dict) -> float:
    metrics = card["metrics"]
    return metrics["folds_positive"] / metrics["folds_total"] if metrics.get("folds_total") else 0.0


def _rank_key(entry: dict):
    card = entry["scorecard"]
    expectancy = _expectancy(card)
    deflated = entry.get("deflated_t")
    return (-(expectancy if expectancy is not None else -1e18), -_fold_fraction(card),
            -(deflated if deflated is not None else -1e18),
            f"{card['symbol']}|{card['interval']}|{card['strategy']}")


def _failing_key(entry: dict):
    card = entry["scorecard"]
    ok = sum(1 for check in card["checks"] if check["ok"])
    return (-ok, *_rank_key(entry))


# --------------------------------------------------------------------------- saving

def strategy_key(name: str | None) -> str | None:
    """Canonical strategy family name for matching runs to scorecards (sma -> sma_cross, ema -> ema_cross)."""
    if not name:
        return None
    from .backtest import resolve_strategy
    try:
        canonical = resolve_strategy(name)[0]
    except ValueError:
        canonical = str(name).strip()
    return STRATEGY_ALIASES.get(canonical.lower(), canonical)


def _rows_for(result: dict, sweep_id: str, generated_at: str) -> list[tuple]:
    details = result.get("details") or {}
    ranked = {row["key"]: row["rank"] for row in (result.get("summary") or {}).get("ranked", [])}
    rows = []
    for card in result.get("scorecards") or []:
        key = f"{card['symbol']}|{card['horizon']}|{card['interval']}|{card['strategy']}"
        detail = details.get(key) or {}
        folds = detail.get("folds") or []
        fold_net = [float(f["test_net_pnl"]) for f in folds if _finite(f.get("test_net_pnl")) is not None]
        fold_net = fold_net[-MAX_STORED_FOLDS:]
        raw_pnls = detail.get("oos_pnls") or []
        pnls = [float(v) for v in raw_pnls if _finite(v) is not None][:MAX_STORED_PNLS + 1]
        if len(pnls) > MAX_STORED_PNLS:
            pnls = []          # too many to keep: the exact net in the metrics is used for tax instead
        mt = detail.get("multiple_testing") or {}
        compact = {k: detail[k] for k in ("series_trials", "searched", "bars", "fingerprint", "per_fold_tax_sum")
                   if k in detail}
        compact["multiple_testing"] = {k: mt.get(k) for k in ("method", "t_stat", "expected_max_t", "deflated_t",
                                                                "p_bonferroni", "clears_hurdle", "trials")}
        rows.append((card["symbol"], card["horizon"], card["interval"], card["strategy"], sweep_id, generated_at,
                     int(bool(card["passed"])), ranked.get(key), _expectancy(card), _fold_fraction(card),
                     _finite(mt.get("deflated_t")), json.dumps(card, default=str), json.dumps(pnls),
                     json.dumps(fold_net), json.dumps(compact, default=str)))
    return rows


_SEARCH_COLUMNS = """symbol, horizon, interval, strategy, json_extract(detail, '$.searched') AS searched,
    COALESCE(json_extract(detail, '$.horizon_trials'), json_extract(detail, '$.multiple_testing.trials')) AS total"""


def _keep_search_counts(connection, rows: list[tuple]) -> list[tuple]:
    """``rows`` with each card's largest search so far carried into its detail, so replacing a card with one from a
    smaller sweep never lowers the symbol's search count. Call inside the write transaction that stores them."""
    previous = {}
    for symbol in {row[0] for row in rows}:
        for old in connection.execute(f"SELECT {_SEARCH_COLUMNS} FROM strategy_scorecards WHERE symbol = ?", (symbol,)):
            previous[tuple(old)[:4]] = (int(old["searched"] or 0), int(old["total"] or 0))
    out = []
    for row in rows:
        detail = json.loads(row[-1])
        searched, total = previous.get(row[:4], (0, 0))
        searched = max(searched, int(detail.get("searched") or 0))
        if searched:
            detail["searched"] = searched
        detail["horizon_trials"] = max(total, int(detail["multiple_testing"].get("trials") or 0))
        out.append((*row[:-1], json.dumps(detail, default=str)))
    return out


def symbol_trials(connection, symbol: str | None = None) -> dict[str, int]:
    """{symbol: configurations ever searched for it} over the stored cards (one small read per card; with ``symbol``
    only that symbol's cards). Symbols without cards are left out: use sweep.symbol_trial_count() for them."""
    from .sweep import symbol_trial_counts
    where, args = (" WHERE symbol = ?", (symbol,)) if symbol else ("", ())
    return symbol_trial_counts(connection.execute(f"SELECT {_SEARCH_COLUMNS} FROM strategy_scorecards{where}", args))


def settle_summary(connection, sweep_result: dict) -> dict:
    """The sweep's summary with every verdict on the largest search per symbol, stored or in this sweep. That is the
    count its cards get once saved, so a small refresh after a large search never reports a pass the card refuses."""
    from .sweep import searches, summarize, symbol_trial_counts
    summary, cards = sweep_result.get("summary") or {}, sweep_result.get("scorecards") or []
    if not cards:
        return summary
    details = sweep_result.get("details") or {}
    rows = searches(cards, details)
    for symbol in {card["symbol"] for card in cards}:
        rows += connection.execute(f"SELECT {_SEARCH_COLUMNS} FROM strategy_scorecards WHERE symbol = ?",
                                   (symbol,)).fetchall()
    return {**summary, **summarize(cards, details, float(sweep_result.get("tax_rate", DEFAULT_TAX_RATE)),
                                   symbol_trial_counts(rows))}


def settle_stored(db_path, sweep_result: dict) -> None:
    """settle_summary for a sweep that is not saved (read only; without a database or its tables nothing changes)."""
    if not Path(db_path).exists():
        return
    try:
        with _connect(db_path) as connection:
            sweep_result["summary"] = settle_summary(connection, sweep_result)
    except sqlite3.OperationalError as error:
        if not _missing_table(error):
            raise


def save_sweep(db_path, sweep_result: dict, *, fetch: bool = False, now: datetime | None = None,
               sweep_id: str | None = None) -> str:
    """Persist one sweep.run_sweep result; each scorecard replaces the previous one for its
    (symbol, horizon, interval, strategy). Returns the sweep id. ``sweep_result["summary"]`` is replaced by the stored
    one (settle_summary), so the caller reports the same verdict as the cards."""
    sweep_id = sweep_id or uuid4().hex
    generated_at = sweep_result.get("generated_at") or _iso(_now(now))
    config = sweep_result.get("config") or {}
    rows = _rows_for(sweep_result, sweep_id, generated_at)
    horizons = config.get("horizons") or sorted({row[1] for row in rows})
    symbols = config.get("symbols") or sorted({row[0] for row in rows})
    with _connect(db_path, write=True) as connection:
        settled = settle_summary(connection, sweep_result)
        summary = {k: v for k, v in settled.items() if k != "ranked"}
        if sweep_result.get("cost_mode"):
            summary["cost_mode"] = sweep_result["cost_mode"]
        connection.execute(
            """INSERT INTO strategy_sweeps (id, generated_at, finished_at, horizons, symbols, config_hash, fetch,
               pass_bar, tax_rate, summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET generated_at = excluded.generated_at, finished_at = excluded.finished_at,
               horizons = excluded.horizons, symbols = excluded.symbols, config_hash = excluded.config_hash,
               fetch = excluded.fetch, pass_bar = excluded.pass_bar, tax_rate = excluded.tax_rate,
               summary = excluded.summary""",
            (sweep_id, generated_at, _iso(_now(now)), json.dumps(horizons), json.dumps(symbols),
             sweep_result.get("config_hash"), int(bool(fetch)),
             json.dumps(sweep_result.get("pass_bar") or DEFAULT_GATE.to_dict()),
             float(sweep_result.get("tax_rate", DEFAULT_TAX_RATE)), json.dumps(summary, default=str)))
        connection.executemany(
            """INSERT INTO strategy_scorecards (symbol, horizon, interval, strategy, sweep_id, generated_at, passed,
               rank, expectancy_after_tax, fold_fraction, deflated_t, scorecard, oos_pnls, fold_net, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(symbol, horizon, interval, strategy) DO UPDATE SET sweep_id = excluded.sweep_id,
               generated_at = excluded.generated_at, passed = excluded.passed, rank = excluded.rank,
               expectancy_after_tax = excluded.expectancy_after_tax, fold_fraction = excluded.fold_fraction,
               deflated_t = excluded.deflated_t, scorecard = excluded.scorecard, oos_pnls = excluded.oos_pnls,
               fold_net = excluded.fold_net, detail = excluded.detail""", _keep_search_counts(connection, rows))
    if "summary" in sweep_result:
        sweep_result["summary"] = settled
    return sweep_id


def _save_unit_scorecards(db_path, sweep_id: str, job: dict, unit_results: list[dict],
                          gate: GateConfig, tax_rate: float) -> None:
    """Persist one completed (symbol, horizon) unit immediately so scorecards appear as each ticker finishes."""
    scorecards = [item["scorecard"] for item in unit_results if isinstance(item, dict) and item.get("scorecard")]
    if not scorecards:
        return
    details = {
        item["detail"]["key"]: item["detail"]
        for item in unit_results
        if isinstance(item, dict) and isinstance(item.get("detail"), dict) and item["detail"].get("key")
    }
    generated_at = _iso(_now())
    rows = _rows_for({"scorecards": scorecards, "details": details, "summary": {}}, sweep_id, generated_at)
    if not rows:
        return
    with _connect(db_path, write=True) as connection:
        connection.execute(
            """INSERT OR IGNORE INTO strategy_sweeps (id, generated_at, finished_at, horizons, symbols, config_hash,
               fetch, pass_bar, tax_rate, summary) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)""",
            (sweep_id, generated_at, generated_at, json.dumps(job["horizons"]), json.dumps(job["symbols"]),
             int(bool(job["fetch"])), json.dumps(gate.to_dict()), float(tax_rate), json.dumps({"in_progress": True})))
        connection.executemany(
            """INSERT INTO strategy_scorecards (symbol, horizon, interval, strategy, sweep_id, generated_at, passed,
               rank, expectancy_after_tax, fold_fraction, deflated_t, scorecard, oos_pnls, fold_net, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(symbol, horizon, interval, strategy) DO UPDATE SET sweep_id = excluded.sweep_id,
               generated_at = excluded.generated_at, passed = excluded.passed, rank = excluded.rank,
               expectancy_after_tax = excluded.expectancy_after_tax, fold_fraction = excluded.fold_fraction,
               deflated_t = excluded.deflated_t, scorecard = excluded.scorecard, oos_pnls = excluded.oos_pnls,
               fold_net = excluded.fold_net, detail = excluded.detail""", _keep_search_counts(connection, rows))


# --------------------------------------------------------------------------- loading

def _read_rows(db_path, horizon: str, symbol: str | None) -> list[sqlite3.Row]:
    query = "SELECT * FROM strategy_scorecards WHERE horizon = ?"
    args: list = [horizon]
    if symbol:
        query += " AND symbol = ?"
        args.append(symbol)
    try:
        with _connect(db_path) as connection:
            return connection.execute(query, args).fetchall()
    except sqlite3.OperationalError as error:
        if _missing_table(error):
            return []
        raise


def evidence_of(card: dict, detail: dict, trials: int | None = None) -> dict:
    """The full-bar verdict for a re-scored card, computed on read; missing fields are never a pass:
    {"auto_eligible", "evidence", "evidence_reasons", "evidence_warnings", "symbol_trials", "search_hurdle_t",
    "deflated_t", "clears_search_hurdle"}. ``trials`` is the symbol's search count (symbol_trials).

    ``evidence_warnings`` never change the verdict: they say where the tested rule and the published settings differ."""
    from .sweep import ENGINE_RULES, expected_max_z, symbol_trial_count
    trials = trials or symbol_trial_count()
    hurdle = expected_max_z(trials)
    t_stat = _finite((detail.get("multiple_testing") or {}).get("t_stat"))
    deflated = None if t_stat is None else round(t_stat - hurdle, 4)
    spy = card.get("spy_benchmark")
    tested = card["engine_rules"] if type(card.get("engine_rules")) is int else None
    reasons, warnings = [], []
    if deflated is None or not isinstance(spy, dict):
        reasons.append("Run a refresh: this result was stored without the search or SPY comparison.")
    elif tested is None or tested < ENGINE_RULES:
        reasons.append("Run a refresh: this result was tested under older simulation rules "
                       f"({'not recorded' if tested is None else f'version {tested}'}, now {ENGINE_RULES}).")
    elif tested != ENGINE_RULES:   # AS4-3: a newer revision (after a rollback) is not the rules this app runs either
        reasons.append(f"Run a refresh: this result was tested under newer simulation rules (version {tested}) than "
                       f"this app runs (version {ENGINE_RULES}).")
    if deflated is not None and deflated <= 0:
        reasons.append(f"Its t of {t_stat:.2f} is not above {hurdle:.2f}, the best expected from {trials} random "
                       "configurations (the number searched for this symbol).")
    if isinstance(spy, dict) and not (spy.get("status") == "ok" and spy.get("beats") is True):
        reasons.append("It does not beat SPY held at the same risk over the same sessions." if spy.get("status") == "ok"
                       else f"The SPY comparison is unavailable. {spy.get('reason') or ''}".strip())
    scope = card.get("evidence_scope") or {}
    latest = scope.get("published_variant") or {}
    if _finite(latest.get("net_pnl")) is not None and latest["net_pnl"] < 0:
        warnings.append(f"The published settings lost ${-latest['net_pnl']:,.2f} in the {latest.get('folds')} of "
                        f"{scope.get('folds')} out-of-sample folds that used them; the pass comes from the whole rolling "
                        "rule, which re-picks its settings each fold.")
    passed = bool(card.get("passed"))
    return {"auto_eligible": passed and not reasons, "evidence": FAILS if not passed else WEAK if reasons else ELIGIBLE,
            "evidence_reasons": reasons, "evidence_warnings": warnings, "symbol_trials": trials,
            "search_hurdle_t": round(hurdle, 4), "deflated_t": deflated,
            "clears_search_hurdle": deflated is not None and deflated > 0}


def _entry(row: sqlite3.Row, gate: GateConfig, tax_rate: float, trials: int | None = None) -> dict:
    card = rescore(json.loads(row["scorecard"]), gate, tax_rate, oos_pnls=json.loads(row["oos_pnls"]))
    verdict = evidence_of(card, json.loads(row["detail"]), trials)
    # The card is shown on its own (Scorecard.vue), so it carries the same verdict.
    card.update({key: verdict[key] for key in ("auto_eligible", "evidence", "evidence_reasons", "evidence_warnings")})
    return {"symbol": card["symbol"], "horizon": card["horizon"], "strategy": card["strategy"],
            "params": card.get("params") or {}, "exit_profile": card.get("exit_profile"),
            "interval": card["interval"], "scorecard": card, "generated_at": row["generated_at"],
            "cost_profile": card.get("cost_profile"), "data_depth": card.get("data_depth"),
            "benchmark": card.get("benchmark"), "spy_benchmark": card.get("spy_benchmark"),
            **verdict}


def stored_entries(db_path, horizon: str, symbol: str | None, gate: GateConfig, tax_rate: float) -> list[dict]:
    """Every stored card of the horizon (or one symbol's), re-scored with its full-bar verdict."""
    rows = _read_rows(db_path, horizon, symbol)
    if not rows:
        return []
    with _connect(db_path) as connection:
        trials = symbol_trials(connection, symbol)
    return [_entry(row, gate, tax_rate, trials.get(row["symbol"])) for row in rows]


def _live_gate(gate: GateConfig) -> GateConfig:
    """The owner's pass bar, never looser than the default one in any field."""
    own, least = gate.to_dict(), DEFAULT_GATE.to_dict()
    return GateConfig(**{name: (min if name == "max_drawdown_pct" else max)(own[name], least[name]) for name in own})


def _live_evidence(entry: dict, now: datetime, min_trades: int) -> tuple[dict, list[str]]:
    """What a live run needs from one re-scored card, and every reason it may not use it."""
    from .exits import ExitProfile
    card = entry["scorecard"]
    metrics, reasons = card["metrics"], [check["label"] for check in card["checks"] if not check["ok"]]
    reasons += entry["evidence_reasons"]
    scope = card.get("evidence_scope") or {}
    published = scope.get("published_variant") or {}
    net, trades, folds = (_finite(published.get(name)) for name in ("net_pnl", "trades", "folds"))
    if None in (net, trades, folds):
        reasons.append("Run a refresh: this result does not say what its published settings earned.")
    else:
        if net <= 0:
            reasons.append("Its published settings made no money after costs in their own test periods "
                           f"({'-' if net < 0 else ''}${abs(net):,.2f}).")
        if trades < min_trades:
            reasons.append(f"Its published settings made {trades:.0f} trades in {folds:.0f} test periods of their own, too few "
                           f"for a bar of {min_trades}.")
        total_folds = _finite(scope.get("folds"))
        if max(folds, total_folds or 0) > 1:
            trade_folds = _finite(published.get("trade_folds"))
            if trade_folds is None or not 2 <= trade_folds <= folds:
                coverage = "Coverage is missing." if trade_folds is None else f"Trades cover {trade_folds:.0f} test periods."
                reasons.append(f"Published settings need trades in at least two distinct test periods. {coverage}")
    generated = _parse_time(entry["generated_at"])
    age = None if generated is None else now - generated
    if age is None or age < timedelta(0):
        reasons.append("Run a refresh: the date of this result is missing or in the future.")
    elif age > LIVE_MAX_AGE:
        reasons.append(f"Run a refresh: this result is {age / timedelta(days=1):.1f} days old, the limit is "
                       f"{LIVE_MAX_AGE.days}.")
    tested_until = _parse_time((card.get("period") or {}).get("end"))
    if tested_until is None:
        reasons.append("Run a refresh: this result does not say when its tested period ended.")
    elif tested_until > now:
        reasons.append("Run a refresh: its tested period ends in the future.")
    elif now - tested_until > LIVE_MAX_AGE:
        reasons.append(f"Its tested prices end {(now - tested_until) / timedelta(days=1):.1f} days ago, the limit is "
                       f"{LIVE_MAX_AGE.days}. Download newer price history and run a refresh.")
    strategy, params, usable = entry["strategy"], None, True
    try:
        strategy = resolve_strategy(strategy)
        params, usable = validated_params(strategy, entry["params"])
        usable = usable and ExitProfile.from_dict(entry["exit_profile"]).horizon == entry["horizon"]
    except (AttributeError, KeyError, TypeError, ValueError):
        usable = False
    if not usable:
        reasons.append("Its strategy, settings or exit profile cannot run live.")
    elif entry["exit_profile"].get("scale_out"):
        reasons.append("It was tested selling in parts, and a live position is sold at once.")
    return {"strategy": strategy, "label": strategy_label(strategy), "params": params,
            "interval": entry["interval"], "horizon": entry["horizon"], "exit_profile": entry["exit_profile"],
            "entry_rule": "state", "side": "long", "generated_at": entry["generated_at"], "numbers": {
                "trades": metrics["trades"], "net_pnl": metrics["net_pnl"],
                "net_pnl_after_tax": metrics["net_pnl_after_tax"], "profit_factor": _finite(metrics.get("profit_factor")),
                "max_drawdown_pct": metrics["max_drawdown_pct"], "published": published,
                "tested_until": (card.get("period") or {}).get("end"), "age_days": None if age is None else round(age / timedelta(days=1), 2)}}, reasons


def qualified(connection, symbol: str, horizon: str, interval: str, now: datetime) -> dict:
    """The one strategy a LIVE run may use for ``symbol`` on exactly ``interval``, or the reason there is none. PAPER
    does not use it: it is stricter than automatic selection there and has no override.

    A card qualifies when it passes the full bar (evidence_of, with the current simulation rules; the owner's pass bar
    counts only where it is stricter than the default), its published settings made money after costs over enough trades
    of their own folds, it does not scale out, and both the card and its last tested bar are at most LIVE_MAX_AGE old.
    A card that cannot be read is refused. Several: the best by _rank_key. Swing never qualifies: a live lot is closed
    before the end of the day. Stored cards are long only (the refresh job never sweeps shorts).

    {"qualified": True, "reason": None, "evidence_id", "strategy", "params", "entry_rule", "exit_profile", ...,
    "numbers"} can be passed as a member to signal_core.evaluate_strategies. Otherwise {"qualified": False, "reason",
    "reasons"}, about the closest result. One read by primary key covers the cards and the symbol's search count."""
    from .sweep import symbol_trial_counts
    if now.utcoffset() is None:
        raise ValueError("now must have a timezone.")
    symbol = str(symbol).upper()
    if horizon == "swing":
        reason = "A live position is closed before the end of the day, and swing results hold overnight."
        return {"qualified": False, "reason": reason, "reasons": [reason]}
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(f"""SELECT {_SEARCH_COLUMNS}, rowid AS id, generated_at, scorecard, oos_pnls, detail
                              FROM strategy_scorecards WHERE symbol = ?""", (symbol,)).fetchall()
    exact = [row for row in rows if (row["horizon"], row["interval"]) == (horizon, interval)]
    if not exact:
        reason = f"{symbol} has no {horizon} {interval} test result. Run a refresh."
        return {"qualified": False, "reason": reason, "reasons": [reason]}
    trials = symbol_trial_counts(tuple(row)[:6] for row in rows)[symbol]
    gate, tax_rate = _stored_gate(connection)
    gate, found = _live_gate(gate), []
    for row in exact:
        try:
            entry = _entry(row, gate, tax_rate, trials)
            evidence, reasons = _live_evidence(entry, now, gate.min_trades)
        except (AttributeError, KeyError, TypeError, ValueError):
            found.append((math.inf, (), {"label": strategy_label(row["strategy"])},
                          ["This result cannot be read. Run a refresh."]))
            continue
        evidence["evidence_id"] = f"{row['id']}:{row['generated_at']}"
        found.append((len(reasons), _rank_key(entry), evidence, reasons))
    _, _, evidence, reasons = min(found, key=lambda item: item[:2])
    if reasons:
        return {"qualified": False, "reasons": reasons,
                "reason": f"None of {len(exact)} results qualifies. Closest is {evidence['label']}: {reasons[0]}"}
    return {"qualified": True, "reason": None, **evidence}


def normalize_symbol(symbol: str | None) -> str | None:
    if symbol is None or not str(symbol).strip():
        return None
    symbol = str(symbol).strip()
    if not SYMBOL_PATTERN.match(symbol):
        raise ValueError("Symbol must be 1-16 letters, digits, dots or dashes starting with a letter.")
    return symbol.upper()


def load_recommendations(db_path, horizon: str, symbol: str | None = None, gate: GateConfig | None = None,
                         tax_rate: float | None = None, now: datetime | None = None, *,
                         max_age: timedelta = DEFAULT_MAX_AGE) -> dict:
    """The GET /api/recommendations payload, re-scored against ``gate`` and ``tax_rate``.

    items   passing scorecards, those eligible for automatic selection first, each group ranked by after-tax OOS
            expectancy per trade, then positive-fold fraction, then the deflated t-statistic.
    failing the best failing candidates (at most MAX_FAILING), for display only."""
    spec = horizon_mod.get_horizon(horizon)
    symbol = normalize_symbol(symbol)
    if gate is None or tax_rate is None:
        stored_gate, stored_tax = get_gate(db_path)
        gate = gate or stored_gate
        tax_rate = stored_tax if tax_rate is None else tax_rate
    tax_rate = validate_rate(tax_rate)
    entries = stored_entries(db_path, spec.name, symbol, gate, tax_rate)
    passing = sorted((e for e in entries if e["scorecard"]["passed"]),
                     key=lambda e: (not e["auto_eligible"], *_rank_key(e)))
    failing = sorted((e for e in entries if not e["scorecard"]["passed"]), key=_failing_key)[:MAX_FAILING]
    for position, entry in enumerate(passing, 1):
        entry["rank"] = position
    newest = max((t for t in (_parse_time(entry["generated_at"]) for entry in entries) if t), default=None)
    current = _now(now)
    stale = newest is None or current - newest > max_age
    notes = []
    if not entries:
        notes.append(f"No {spec.label.lower()} results yet{' for ' + symbol if symbol else ''}. "
                     "Run a refresh to evaluate strategies on cached history.")
    elif stale:
        notes.append(f"These results are older than {max_age.days} days; run a refresh.")
    if entries and not passing:
        notes.append(f"None of the {len(entries)} {spec.label.lower()} strategy results pass the current bar after "
                     f"costs and {tax_rate:.0%} tax. Do not trade these strategies on this evidence.")
    weak = sum(not entry["auto_eligible"] for entry in passing)
    if weak:
        notes.append(f"{weak} of {len(passing)} results pass the base bar only: their t is not above the best expected "
                     "from that many random configurations, they do not beat SPY at the same risk, or they need a refresh. "
                     "Automatic selection never activates them, and a fixed-strategy run needs your acknowledgement.")
    return {"horizon": spec.name, "symbol": symbol, "generated_at": _iso(newest) if newest else None,
            "stale": stale, "pass_bar": gate.to_dict(), "tax_rate": tax_rate, "none_pass": not passing,
            "items": passing, "failing": failing, "total": len(entries), "notes": notes}


# --------------------------------------------------------------------------- gate acknowledgement

def gate_evidence(db_path, symbol: str, horizon: str, strategy: str | None, interval: str | None = None) -> dict:
    """Stored-scorecard verdict for starting a run, under the CURRENT full bar and tax rate.

    Returns {"status": "none" | "passed" | "weak" | "failed", "failing_checks": [labels], "scorecard": card | None}.
    "weak" passes the base bar only; its ``failing_checks`` are the evidence reasons.
    The scorecard for the run's interval is used when one exists; otherwise any interval of the horizon counts
    and one passing interval is enough."""
    key = strategy_key(strategy)
    if not key or not horizon:
        return {"status": "none", "failing_checks": [], "scorecard": None}
    try:
        with _connect(db_path) as connection:
            rows = connection.execute(
                "SELECT * FROM strategy_scorecards WHERE horizon = ? AND symbol = ? AND strategy = ?",
                (horizon, str(symbol).upper(), key)).fetchall()
            trials = symbol_trials(connection, str(symbol).upper()).get(str(symbol).upper())
    except sqlite3.OperationalError as error:
        if _missing_table(error):
            return {"status": "none", "failing_checks": [], "scorecard": None}
        raise
    if not rows:
        return {"status": "none", "failing_checks": [], "scorecard": None}
    gate, tax_rate = get_gate(db_path)
    cards = [_entry(row, gate, tax_rate, trials)["scorecard"] for row in rows]
    exact = [card for card in cards if card["interval"] == interval]
    pool = exact or cards
    for status, winner in (("passed", next((card for card in pool if card["auto_eligible"]), None)),
                           ("weak", next((card for card in pool if card["passed"]), None))):
        if winner:
            return {"status": status, "failing_checks": list(winner["evidence_reasons"]), "scorecard": winner}
    card = pool[0]
    return {"status": "failed", "failing_checks": [c["label"] for c in card["checks"] if not c["ok"]],
            "scorecard": card}


def scorecard_coverage(db_path, symbols: list[str] | tuple[str, ...]) -> dict[str, dict]:
    """Bounded read of stored scorecard coverage per symbol across all horizons (re-scored against current gate).
    ``passing`` counts the base bar, ``eligible`` the full bar."""
    clean = [str(s).upper() for s in symbols if s]
    out = {sym: {"horizons": [], "passing": 0, "eligible": 0, "total": 0, "scored": False} for sym in clean}
    if not clean:
        return out
    placeholders = ",".join("?" for _ in clean)
    try:
        with _connect(db_path) as connection:
            rows = connection.execute(
                f"SELECT * FROM strategy_scorecards WHERE symbol IN ({placeholders})",
                clean,
            ).fetchall()
            trials = {}
            for sym in {row["symbol"] for row in rows}:
                trials.update(symbol_trials(connection, sym))
    except sqlite3.OperationalError as error:
        if _missing_table(error):
            return out
        raise
    gate, tax_rate = get_gate(db_path)
    horizons_by_sym: dict[str, set[str]] = {sym: set() for sym in clean}
    for row in rows:
        sym = str(row["symbol"]).upper()
        if sym not in out:
            continue
        card = _entry(row, gate, tax_rate, trials.get(row["symbol"]))["scorecard"]
        out[sym]["eligible"] += card["auto_eligible"]
        out[sym]["total"] += 1
        out[sym]["scored"] = True
        horizons_by_sym[sym].add(row["horizon"])
        if card["passed"]:
            out[sym]["passing"] += 1
    for sym, hs in horizons_by_sym.items():
        out[sym]["horizons"] = [h for h in ("scalp", "intraday", "swing") if h in hs]
    return out


def unscored_symbols(db_path, symbols: list[str] | tuple[str, ...]) -> list[str]:
    """Symbols from ``symbols`` that currently have zero stored scorecards (preserving input priority order)."""
    coverage = scorecard_coverage(db_path, symbols)
    return [sym for sym in (str(s).upper() for s in symbols if s) if not coverage.get(sym, {}).get("scored")]


def require_acknowledgement(db_path, symbol: str, horizon: str | None, strategy: str | None,
                            interval: str | None, acknowledged: bool | None) -> None:
    """Raise ValueError (HTTP 409) when stored evidence fails the current full bar and the start was not acknowledged."""
    if not horizon or acknowledged is True:
        return
    evidence = gate_evidence(db_path, symbol, horizon, strategy, interval)
    if evidence["status"] not in ("failed", "weak"):
        return
    card = evidence["scorecard"]
    verdict = "did not pass the strategy gate" if evidence["status"] == "failed" else "passes the base bar only"
    raise ValueError(
        f"{card['strategy']} on {card['symbol']} ({horizon}, {card['interval']}) {verdict}: "
        + " ".join(evidence["failing_checks"])
        + " Set gate_acknowledged to true to start it anyway as a paper run.")


# --------------------------------------------------------------------------- refresh jobs

_SECRET = re.compile(r"(?i)(api[_-]?key|apikey|token|secret|password|authorization|bearer|client[_-]?id)"
                     r"(\s*[=:]\s*|\s+)\S+")


def safe_error(error: BaseException) -> str:
    """A short message for the job record: validation text for ValueError (with anything secret-looking
    redacted), otherwise only the error type. Full tracebacks go to the server log."""
    if isinstance(error, ValueError):
        text = _SECRET.sub(r"\1=[redacted]", str(error))[:300]
        return text or "The refresh was rejected."
    return f"The refresh failed ({type(error).__name__}). See the server log."


def parse_refresh(body) -> dict:
    """Validate a POST /api/recommendations/refresh body.

    Accepts horizon or horizons, symbol or symbols, and fetch (bool, default false). Without horizons all three
    run; without symbols the six-symbol universe runs. Raises ValueError for anything invalid."""
    body = {} if body is None else body
    if not isinstance(body, dict):
        raise ValueError("The refresh request must be a JSON object.")
    unknown = sorted(set(body) - {"horizon", "horizons", "symbol", "symbols", "fetch"})
    if unknown:
        raise ValueError(f"Unknown field(s): {', '.join(unknown)}.")
    fetch = body.get("fetch", False)
    if not isinstance(fetch, bool):
        raise ValueError("fetch must be true or false.")

    def listed(single, plural, limit):
        values = []
        if body.get(single) is not None:
            values.append(body[single])
        if body.get(plural) is not None:
            if not isinstance(body[plural], list):
                raise ValueError(f"{plural} must be a list.")
            values.extend(body[plural])
        if len(values) > limit:
            raise ValueError(f"At most {limit} {plural} per refresh.")
        if any(not isinstance(v, str) for v in values):
            raise ValueError(f"{plural} must be strings.")
        return values

    horizons = [horizon_mod.get_horizon(h).name for h in listed("horizon", "horizons", 3)]
    symbols = [normalize_symbol(s) for s in listed("symbol", "symbols", MAX_REFRESH_SYMBOLS)]
    if any(s is None for s in symbols):
        raise ValueError("Symbols must not be empty.")
    dedupe = lambda items: list(dict.fromkeys(items))  # noqa: E731
    return {"horizons": dedupe(horizons) or list(horizon_mod.HORIZONS),
            "symbols": dedupe(symbols) or list(horizon_mod.UNIVERSE), "fetch": fetch}


class RefreshRegistry:
    """In-memory refresh jobs; at most one running at a time. ``runner`` defaults to sweep.run_sweep_async."""

    def __init__(self, runner=None, *, max_jobs: int = MAX_JOBS):
        self.runner = runner
        self.max_jobs = max_jobs
        self.jobs: dict[str, dict] = {}
        self.tasks: dict[str, asyncio.Task] = {}

    def running(self) -> dict | None:
        return next((job for job in self.jobs.values() if job["status"] == "running"), None)

    def public(self, job: dict) -> dict:
        return {key: (dict(value) if isinstance(value, dict) else list(value) if isinstance(value, list) else value)
                for key, value in job.items()}

    def get(self, job_id: str) -> dict | None:
        job = self.jobs.get(job_id)
        return self.public(job) if job else None

    def start(self, db_path, request: dict, *, now: datetime | None = None) -> tuple[dict, bool]:
        """Start a refresh (or return the running one). Must be called from the event loop.
        Returns (job, reused)."""
        active = self.running()
        if active is not None:
            return self.public(active), True
        while len(self.jobs) >= self.max_jobs:
            oldest = next(key for key, job in self.jobs.items() if job["status"] != "running")
            self.jobs.pop(oldest)
        job_id = uuid4().hex
        total = len(request["symbols"]) * len(request["horizons"])
        job = {"job_id": job_id, "id": job_id, "status": "running", "created": _iso(_now(now)), "finished": None,
               "horizons": list(request["horizons"]), "symbols": list(request["symbols"]),
               "fetch": bool(request["fetch"]), "progress": {"done": 0, "total": total, "current": None},
               "sweep_id": None, "summary": None, "error": None}
        self.jobs[job_id] = job
        if job["fetch"]:
            log.warning("Recommendation refresh %s will download price history from Schwab for %s (%s); "
                        "this spends API calls.", job_id, ",".join(job["symbols"]), ",".join(job["horizons"]))
        else:
            log.info("Recommendation refresh %s uses cached history only.", job_id)
        self.tasks[job_id] = asyncio.create_task(self._run(job, Path(db_path)))
        return self.public(job), False

    async def _run(self, job: dict, db_path: Path) -> None:
        gate_ref = [DEFAULT_GATE, DEFAULT_TAX_RATE]

        def progress(unit, unit_results):
            job["progress"]["done"] += 1
            job["progress"]["current"] = unit
            if unit_results:
                try:
                    _save_unit_scorecards(db_path, job["job_id"], job, unit_results, gate_ref[0], gate_ref[1])
                except sqlite3.Error:
                    log.warning("Incremental scorecard save skipped for %s; final save will persist.", unit)

        try:
            gate, tax_rate = await asyncio.to_thread(get_gate, db_path)
            gate_ref[:] = [gate, tax_rate]
            runner = self.runner
            if runner is None:
                from .sweep import run_sweep_async
                # Measured spreads where a fresh calibration exists, the default table otherwise (backend/costs.py).
                runner = partial(run_sweep_async, cost_mode="measured")
            result = await runner(job["symbols"], job["horizons"], db_path=db_path, fetch=job["fetch"], gate=gate,
                                  tax_rate=tax_rate, progress=progress)
            job["sweep_id"] = await asyncio.to_thread(
                save_sweep, db_path, result, fetch=job["fetch"], sweep_id=job["job_id"]
            )
            summary = result.get("summary") or {}
            job["summary"] = {k: summary.get(k) for k in ("total", "passed", "none_pass", "passed_after_haircut",
                                                          "message")}
            job["status"] = "done"
        except asyncio.CancelledError:
            job.update(status="cancelled", error="The refresh was cancelled.")
            raise
        except Exception as error:  # noqa: BLE001 - recorded without secrets; traceback to the log
            log.exception("Recommendation refresh %s failed", job["job_id"])
            job.update(status="error", error=safe_error(error))
        finally:
            job["finished"] = _iso(_now())
            self.tasks.pop(job["job_id"], None)

    async def shutdown(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


REFRESH = RefreshRegistry()
