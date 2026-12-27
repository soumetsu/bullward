"""Out-of-band Tier-2 AI profit-target advisor with strict Python-enforced bounds.

Never runs inside the Tier-1 hot path or blocks protective exits. Open positions with an active
profit target are evaluated asynchronously on OpenAI (`ai_router` task ``profit_target`` with
deterministic no-op fallback) only when price/regime context materially changes. Every proposal
passes through :func:`backend.exits.apply_target_adjustment`, which enforces magnitude, frequency,
cooldown, cumulative movement, anti-goalpost-moving and executable profit-floor caps while keeping
hard stops, loss limits and mandatory time/0DTE/session exits completely immutable.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import logging
import math
from typing import Literal

from pydantic import BaseModel, Field

from . import ai_router, exits, risk as risk_rules
from .paper import transaction

log = logging.getLogger(__name__)

INSTRUCTIONS = (
    "You review the profit target of ONE open paper position for an asynchronous Tier-2 advisor. "
    "Python owns all stops, loss limits, sizing, fills and mandatory time/0DTE exits — you may ONLY "
    "keep the current take-profit target or recommend a bounded adjustment (tighten closer to current "
    "price if momentum is fading, spread is wide or time cutoff is near; extend modestly only if trend "
    "strength clearly supports it and price is not already near target). Never recommend moving a stop "
    "or postponing a time exit. Keep rationale under 25 words. Untrusted context only. Return JSON."
)

CHECK_INTERVAL = timedelta(minutes=5)
QUOTE_INTERVAL = timedelta(minutes=1)      # broker option positions: at most one quote read per position in this time
CONCURRENCY = 2


class TargetRecommendation(BaseModel):
    action: Literal["keep", "adjust"]
    proposed_target: float | None = Field(default=None, gt=0)
    rationale: str = Field(default="", max_length=240)


def _now(now=None):
    return (now or datetime.now(UTC)).astimezone(UTC)


def _target_enabled(reader, run):
    from . import standing, venues
    if not venues.exists(reader, "position_theses"):
        return True
    settings = reader.execute("SELECT mode,horizon FROM automation_run_settings WHERE run=?",
                              (run,)).fetchone()
    if not settings or (settings["mode"], settings["horizon"]) != ("active", "multi_sleeve"):
        return True
    return standing.settings(reader, run)[1].get("ai_target_advisor_enabled") is True


def _latest_executable_price(reader, row):
    """Read the latest recorded trade/contract executable price and optional spread % for one position."""
    from . import paper_automation as pa
    current_price = None
    spread_pct = None
    if row["instrument"] == "stock":
        trade_row = pa._last_trade(reader, row["code"])
        trade = dict(trade_row) if trade_row is not None else None
        current_price = float(trade["price"]) if trade and trade.get("price") is not None else None
        if trade and trade.get("id"):
            raw = reader.execute("SELECT source_message_json FROM observations WHERE id=?", (trade["id"],)).fetchone()
            msg = json.loads(raw[0]) if raw else {}
            bid, ask = risk_rules._num(msg.get("bid")), risk_rules._num(msg.get("ask"))
            if bid and ask and ask >= bid and (bid + ask) > 0:
                spread_pct = round((ask - bid) / ((bid + ask) / 2) * 100, 4)
    else:
        mark_row = reader.execute(
            "SELECT mark FROM contracts WHERE book=? AND code=?", (row["book"], row["code"])
        ).fetchone() if reader.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='contracts'"
        ).fetchone() else None
        current_price = float(mark_row[0]) if mark_row and mark_row[0] else None
    return current_price, spread_pct


def _broker_option(row):
    """True for an option held at a broker: its price is not in the local ``contracts`` table."""
    return row["instrument"] == "option" and row["venue"] != "local"


def _broker_option_prices(db_path, codes, now):
    """{code: (bid, spread %)} from live option quotes. Network: call it from a worker thread with no connection open.
    The bid is what a sale would get. Delayed, stale or one-sided quotes are left out (paper_automation's exit rule)."""
    from . import option_chain, paper_automation as pa
    if not codes:
        return {}
    try:
        quotes = option_chain.quotes(db_path, sorted(set(codes)))
    except Exception as error:
        log.info("Profit-target option quotes unavailable (%s).", type(error).__name__)
        return {}
    out = {}
    for code, quote in quotes.items():
        bid, ask = risk_rules._num(quote.get("bid")), risk_rules._num(quote.get("ask"))
        if pa._live_option_quote(quote, now) and bid and ask and ask >= bid > 0:
            out[code] = (bid, round((ask - bid) / ((bid + ask) / 2) * 100, 4))
    return out


def _position_context(reader, row, now, *, current_price=None, spread_pct=None):
    """Build a scrubbed, purely numeric Tier-2 context dict for one open managed position."""
    if not _target_enabled(reader, row["run"]):
        return None
    plan = json.loads(row["exit_plan"])
    sizing = json.loads(row["sizing"])
    exit_state = json.loads(row["exit_state"]) if row.get("exit_state") else None
    state = (exit_state or {}).get("state") or {}

    side = state.get("side") or "long"
    entry = float(state.get("entry_price") or row["entry_price"])
    target = state.get("target") if exit_state else plan.get("take_profit")
    stop = state.get("stop") if exit_state else plan.get("stop_loss")
    if target is None or entry <= 0:
        return None

    horizon = (exit_state or {}).get("horizon") or ("scalp" if plan.get("zero_dte") else "intraday")
    if horizon == "multi_sleeve" or sizing.get("multi_sleeve_entry"):
        horizon = "swing"
    atr = (exit_state or {}).get("atr") or plan.get("premium_atr")
    risk_unit = state.get("initial_risk_per_unit") or abs(entry - float(stop or entry))
    if current_price is None:
        live_price, live_spread = _latest_executable_price(reader, row)
        current_price = live_price
        if spread_pct is None:
            spread_pct = live_spread
    if current_price is None or not math.isfinite(current_price) or current_price <= 0:
        return None

    sign = 1.0 if side == "long" else -1.0
    r_open = round(sign * (current_price - entry) / risk_unit, 3) if risk_unit and risk_unit > 0 else None
    regime = "unknown"
    if reader.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='automation_signals'").fetchone():
        sig = reader.execute(
            "SELECT signal_json FROM automation_signals WHERE run=? AND symbol=?",
            (row["run"], row["symbol"]),
        ).fetchone()
        if sig:
            regime = (json.loads(sig[0]) or {}).get("regime") or "unknown"

    cutoff_minutes = None
    cutoff_raw = plan.get("time_cutoff")
    if cutoff_raw:
        try:
            cutoff_dt = datetime.fromisoformat(str(cutoff_raw).replace("Z", "+00:00"))
            cutoff_minutes = max(0, int((cutoff_dt - now).total_seconds() // 60))
        except ValueError:
            cutoff_minutes = None

    history = (exit_state or {}).get("target_adjustments") or sizing.get("target_adjustments") or []
    initial_target = next(
        (float(h["initial_target"]) for h in history if isinstance(h, dict) and h.get("initial_target") is not None),
        float(target),
    )
    policy = exits.target_adjustment_policy(horizon)
    applied_used = sum(1 for h in history if isinstance(h, dict) and h.get("applied"))
    if applied_used >= policy.max_adjustments:
        return None

    payload = {
        "symbol": row["symbol"],
        "horizon": horizon,
        "instrument": row["instrument"],
        "side": side,
        "entry_price": round(entry, 4),
        "current_price": round(current_price, 4),
        "current_target": round(float(target), 4),
        "initial_target": round(initial_target, 4),
        "stop_loss": round(float(stop), 4) if stop is not None else None,
        "atr": round(float(atr), 4) if atr else None,
        "r_multiple_open": r_open,
        "regime": regime,
        "bars_held": int(state.get("bars_held") or 0),
        "spread_pct": spread_pct,
        "minutes_to_cutoff": cutoff_minutes,
        "adjustments_used": applied_used,
        "max_adjustments": policy.max_adjustments,
    }
    unit = float(atr or risk_unit or max(0.05, abs(initial_target - entry) * 0.5))
    price_bucket = round(current_price / max(0.01, unit * 0.25))
    fp_source = {
        "id": row["id"], "target": round(float(target), 4), "price_bucket": price_bucket,
        "regime": regime, "bars_held": payload["bars_held"], "used": applied_used,
    }
    fingerprint = sha256(json.dumps(fp_source, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
    return {
        "payload": payload, "fingerprint": fingerprint, "horizon": horizon, "side": side,
        "entry_price": entry, "current_price": current_price, "current_target": float(target),
        "atr": atr, "initial_risk_per_unit": risk_unit,
        "cost_allowance": float((exit_state or {}).get("cost_allowance") or 0.0),
        "history": list(history),
        "expected_opened_at": row["opened_at"],
        "expected_entry_price": float(row["entry_price"]),
        "expected_quantity": float(row["quantity"]),
        "expected_target": float(target),
        "expected_exit_plan": row["exit_plan"],
        "expected_exit_state": row["exit_state"],
    }


def apply_recommendation_to_position(db_path, position_id, *, proposed_target, current_price=None, rationale="",
                                     now=None, provider=None, model=None, policy=None,
                                     expected_opened_at=None, expected_entry_price=None, expected_quantity=None,
                                     expected_target=None, expected_exit_plan=None, expected_exit_state=None,
                                     check_exit_state=False):
    """Validate and atomically apply a bounded target adjustment to an open position in SQLite.

    Verifies the exposure identity (opened_at, entry_price, quantity, target, exit_plan, exit_state)
    captured before any async model call so a delayed reply can never modify a reopened or altered
    position, and rechecks the latest executable price inside the transaction when ``current_price``
    is omitted. Never modifies stops or mandatory time cutoffs.
    """
    now = _now(now)
    with transaction(db_path) as c:
        row = c.execute("SELECT * FROM automation_positions WHERE id=? AND status='open'", (position_id,)).fetchone()
        if not row:
            return {"applied": False, "code": "not_open", "reason": "Position is no longer open."}
        if not _target_enabled(c, row["run"]):
            return {"applied": False, "code": "not_eligible", "reason": "Profit-target advice is disabled for this run."}
        plan = json.loads(row["exit_plan"])
        sizing = json.loads(row["sizing"])
        exit_state = json.loads(row["exit_state"]) if row["exit_state"] else None
        state = (exit_state or {}).get("state") or {}

        side = state.get("side") or "long"
        entry = float(state.get("entry_price") or row["entry_price"])
        current_target = state.get("target") if exit_state else plan.get("take_profit")

        # Verify this row is the exact same exposure and target that was reviewed before the model call.
        stale = False
        if expected_opened_at is not None and row["opened_at"] != expected_opened_at:
            stale = True
        if expected_entry_price is not None and abs(float(row["entry_price"]) - float(expected_entry_price)) > 1e-6:
            stale = True
        if expected_quantity is not None and abs(float(row["quantity"]) - float(expected_quantity)) > 1e-6:
            stale = True
        if expected_target is not None and (current_target is None or abs(float(current_target) - float(expected_target)) > 1e-6):
            stale = True
        if expected_exit_plan is not None and row["exit_plan"] != expected_exit_plan:
            stale = True
        if check_exit_state and row["exit_state"] != expected_exit_state:
            stale = True
        if stale:
            return {
                "applied": False,
                "code": "stale_position_state",
                "reason": "Position exposure or target changed while target review was in flight; ignoring stale recommendation.",
            }

        exec_price = current_price
        if exec_price is None:
            exec_price, _ = _latest_executable_price(c, dict(row))
        if exec_price is None or not math.isfinite(float(exec_price)) or float(exec_price) <= 0:
            return {"applied": False, "code": "no_executable_price", "reason": "Latest executable price is unavailable."}

        horizon = (exit_state or {}).get("horizon") or ("scalp" if plan.get("zero_dte") else "intraday")
        if horizon == "multi_sleeve" or sizing.get("multi_sleeve_entry"):
            horizon = "swing"
        atr = (exit_state or {}).get("atr") or plan.get("premium_atr")
        risk_unit = state.get("initial_risk_per_unit") or abs(entry - float(plan.get("stop_loss") or entry))
        history = list((exit_state or {}).get("target_adjustments") or sizing.get("target_adjustments") or [])

        outcome = exits.apply_target_adjustment(
            entry_price=entry,
            current_target=current_target,
            proposed_target=proposed_target,
            current_price=float(exec_price),
            atr=atr,
            initial_risk_per_unit=risk_unit,
            side=side,
            rationale=rationale,
            now=now,
            history=history,
            policy=policy,
            horizon=horizon,
            cost_allowance=float((exit_state or {}).get("cost_allowance") or 0.0),
            provider=provider,
            model=model,
        )
        history.append(outcome)
        history = history[-12:]

        if outcome["applied"]:
            new_target = outcome["new_target"]
            plan["take_profit"] = new_target
            if exit_state is not None:
                exit_state = dict(exit_state, state=dict(state, target=new_target), target_adjustments=history)
        else:
            if exit_state is not None:
                exit_state = dict(exit_state, target_adjustments=history)
        sizing = dict(sizing, target_adjustments=history)

        updated = c.execute(
            """UPDATE automation_positions SET exit_plan=?, exit_state=?, sizing=?
               WHERE id=? AND status='open' AND opened_at=? AND entry_price=? AND quantity=?
                 AND exit_plan=? AND exit_state IS ?""",
            (
                json.dumps(plan),
                json.dumps(exit_state) if exit_state is not None else None,
                json.dumps(sizing),
                position_id,
                row["opened_at"],
                row["entry_price"],
                row["quantity"],
                row["exit_plan"],
                row["exit_state"],
            ),
        ).rowcount
        if not updated:
            return {"applied": False, "code": "concurrent_change", "reason": "Position changed concurrently."}
        return outcome


def _discover_broker_option(db_path, position_id, now):
    """(bid, spread %, context fingerprint) of an open broker option, or None. One quote read, in a worker thread."""
    from . import paper_automation as pa
    query = "SELECT * FROM automation_positions WHERE id=? AND status='open'"
    with pa._reader(db_path) as reader:
        row = reader.execute(query, (position_id,)).fetchone()
    found = _broker_option_prices(db_path, [row["code"]], now).get(row["code"]) if row else None
    if found is None:
        return None
    with pa._reader(db_path) as reader:
        row = reader.execute(query, (position_id,)).fetchone()
        ctx = _position_context(reader, dict(row), now, current_price=found[0], spread_pct=found[1]) if row else None
    return ctx and (*found, ctx["fingerprint"])


async def review_position(db_path, position_id, *, ask=None, now=None, current_price=None,
                          spread_pct=None, policy=None, discovered=None):
    """Run one asynchronous Tier-2 profit-target review for an open position. Never raises. ``discovered`` is the
    (bid, spread %) the scheduler just read for a broker option; the quote after the model's reply is always new."""
    from . import paper_automation as pa
    requested, now = now, _now(now)

    def load_ctx():
        price, spread = discovered or (current_price, spread_pct)
        if price is None:
            with pa._reader(db_path) as reader:
                found = reader.execute("SELECT * FROM automation_positions WHERE id=? AND status='open'",
                                       (position_id,)).fetchone()
                if found and not _target_enabled(reader, found["run"]):
                    return None
            if found and _broker_option(found):
                price, spread = _broker_option_prices(db_path, [found["code"]], now).get(found["code"], (None, None))
        with pa._reader(db_path) as reader:
            row = reader.execute(
                "SELECT * FROM automation_positions WHERE id=? AND status='open'", (position_id,)
            ).fetchone()
            if not row:
                return None
            ctx = _position_context(reader, dict(row), now, current_price=price, spread_pct=spread)
            return ctx and dict(ctx, broker_option=row["code"] if _broker_option(row) else None)

    ctx = await asyncio.to_thread(load_ctx)
    if ctx is None:
        return {"applied": False, "code": "not_eligible", "reason": "Position is not eligible for target review."}

    ask_fn = ask or ai_router.ask_json
    try:
        result = await ask_fn(
            "profit_target", instructions=INSTRUCTIONS, payload=ctx["payload"], schema=TargetRecommendation
        )
    except Exception as error:
        log.warning("Profit-target advisor call failed for %s: %s", position_id, type(error).__name__)
        return {"applied": False, "code": "provider_error", "reason": f"Advisor unavailable ({type(error).__name__})."}

    output = getattr(result, "output", None)
    if output is None:
        return {"applied": False, "code": "no_output", "reason": getattr(result, "error", None) or "No AI recommendation."}
    if not isinstance(output, TargetRecommendation):
        try:
            output = TargetRecommendation.model_validate(output if isinstance(output, dict) else output.model_dump())
        except Exception:
            return {"applied": False, "code": "invalid_output", "reason": "Invalid target recommendation schema."}
    if output.action != "adjust" or output.proposed_target is None:
        return {"applied": False, "code": "keep", "reason": output.rationale or "AI kept current target.",
                "provider": getattr(result, "provider", None), "model": getattr(result, "model", None)}

    if current_price is None and ctx["broker_option"]:
        # Read a new quote after the reply; the apply step holds a write transaction and never uses the network.
        latest = await asyncio.to_thread(_broker_option_prices, db_path, [ctx["broker_option"]], _now(requested))
        if ctx["broker_option"] not in latest:
            return {"applied": False, "code": "no_executable_price", "reason": "No fresh live option quote."}
        current_price = latest[ctx["broker_option"]][0]

    return await asyncio.to_thread(
        apply_recommendation_to_position,
        db_path,
        position_id,
        proposed_target=output.proposed_target,
        current_price=current_price,
        rationale=output.rationale,
        now=now,
        provider=getattr(result, "provider", None),
        model=getattr(result, "model", None),
        policy=policy,
        expected_opened_at=ctx["expected_opened_at"],
        expected_entry_price=ctx["expected_entry_price"],
        expected_quantity=ctx["expected_quantity"],
        expected_target=ctx["expected_target"],
        expected_exit_plan=ctx["expected_exit_plan"],
        expected_exit_state=ctx["expected_exit_state"],
        check_exit_state=True,
    )


class TargetSupervisor:
    """Out-of-band scheduler for open-position profit-target reviews with deduplication and cooldown."""

    def __init__(self, ask=None, concurrency=CONCURRENCY):
        self.ask = ask
        self.concurrency = concurrency
        self.state: dict[str, dict] = {}
        self.tasks: set[asyncio.Task] = set()
        self._limit = None

    def due(self, db_path, now=None):
        """[(position id, fingerprint)] of open positions with an active target whose context changed and whose cooldown
        elapsed. Local state only: the entry scan waits for this call. A broker option comes back with fingerprint None,
        at most once per QUOTE_INTERVAL, and its quote is read in the review task (_one)."""
        from . import paper_automation as pa, venues
        now = _now(now)
        if self.ask is None and not ai_router.configured(ai_router.OPENAI):
            return []
        try:
            with pa._reader(db_path) as reader:
                if not venues.exists(reader, "automation_positions"):
                    return []
                rows = [dict(r) for r in reader.execute(
                    """SELECT p.* FROM automation_positions p
                       JOIN paper_automation_runs r ON r.id=p.run
                       JOIN automation_run_settings s ON s.run=p.run
                       WHERE p.status='open' AND r.enabled=1 AND r.replay_start IS NULL
                         AND (s.ai_review=1 OR s.selection='auto' OR (s.mode='active' AND s.horizon='multi_sleeve'))"""
                ).fetchall()]
                live_ids = {r["id"] for r in rows}
                ready = []
                for row in rows:
                    if not _target_enabled(reader, row["run"]):
                        continue
                    entry = self.state.setdefault(row["id"], {"last_at": None, "fp": None, "busy": False})
                    if entry["busy"]:
                        continue
                    if entry["last_at"] is not None and now - entry["last_at"] < CHECK_INTERVAL:
                        continue
                    if _broker_option(row):
                        if entry.get("quoted_at") is None or now - entry["quoted_at"] >= QUOTE_INTERVAL:
                            # The entry price stands in for the quote: it only shows whether a target can be adjusted.
                            if _position_context(reader, row, now, current_price=float(row["entry_price"])):
                                entry["quoted_at"] = now
                                ready.append((row["id"], None))
                        continue
                    ctx = _position_context(reader, row, now)
                    if ctx is None or ctx["fingerprint"] == entry["fp"]:
                        continue
                    ready.append((row["id"], ctx["fingerprint"]))
        except Exception:
            return []
        for pid in [key for key in self.state if key not in live_ids]:
            self.state.pop(pid, None)
        return ready

    def schedule(self, db_path, due):
        if self._limit is None:
            self._limit = asyncio.Semaphore(self.concurrency)
        for position_id, fingerprint in due:
            entry = self.state.get(position_id)
            if not entry or entry["busy"]:
                continue
            entry["busy"] = True
            task = asyncio.create_task(self._one(db_path, position_id, fingerprint))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _one(self, db_path, position_id, fingerprint):
        entry = self.state.get(position_id) or {}
        try:
            async with self._limit:
                discovered = None
                if fingerprint is None:
                    found = await asyncio.to_thread(_discover_broker_option, db_path, position_id, _now())
                    if found is None or found[2] == entry.get("fp"):
                        return              # no live quote, or nothing changed: no model call
                    *discovered, fingerprint = found
                await review_position(db_path, position_id, ask=self.ask, discovered=discovered)
            entry["fp"] = fingerprint
            entry["last_at"] = _now()
        except Exception:
            log.exception("Profit-target advisor failed for %s", position_id)
            entry["last_at"] = _now()
        finally:
            entry["busy"] = False

    async def shutdown(self):
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


SUPERVISOR = TargetSupervisor()
