"""Chronological walk-forward benchmark: Baseline vs Proposed paper automation.

Strictly read-only against cached Schwab bars in backend/data/market-observations.sqlite3.
Uses the exact production walk-forward sweep (backend/sweep.py), cost-aware backtester
(backend/backtest.py), exit state machine (backend/exits.py), risk profiles (backend/risk.py),
and tax/scorecard gates (backend/scorecard.py, backend/costs.py).

Evaluates BOTH individual strategy families AND the complete end-to-end portfolio automation
process (selection, switching, overlap deduplication, risk-profile entry/sizing/exit rules,
and simulated AI usage/cost) separately on:
  1. Development chronological walk-forward period (strictly before holdout cutoff), and
  2. Reserved unseen final holdout period (never used for parameter/indicator selection).

Usage:
  PYTHONPATH=.bullward-local/python python -B -m scripts.benchmark_automation
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime
import json
import math
from pathlib import Path
from statistics import mean
from unittest.mock import patch

from backend import (
    ai_router,
    backtest,
    costs as cost_mod,
    exits,
    horizons,
    indicators,
    paper_automation as pa,
    risk,
    scorecard,
    sweep,
    tax,
    ticker_ranking,
)

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "backend" / "data" / "market-observations.sqlite3"
SYMBOLS = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "TSLA")
STARTING_PER_SYMBOL = 10_000.0
PORTFOLIO_CAPITAL = 60_000.0

# Strict chronological splits:
# - swing 1d: dev < 2025-01-01, validation 2025-01-01..2025-12-31, final year 2026-01-01..2026-12-16
# - intraday/scalp: dev < cutoff <= evaluation window
SPLITS = {
    ("swing", "1d"): datetime(2025, 1, 1, tzinfo=UTC),
    ("intraday", "1h"): datetime(2026, 10, 16, tzinfo=UTC),
    ("intraday", "15m"): datetime(2026, 10, 16, tzinfo=UTC),
    ("scalp", "5m"): datetime(2026, 11, 1, tzinfo=UTC),
}
SWING_FINAL_YEAR_START = datetime(2026, 1, 1, tzinfo=UTC)

BASELINE_SWING_FAMILIES = ("ema_cross", "sma_cross", "macd", "rsi", "adx", "rsi_reversion")
PROPOSED_SWING_FAMILIES = BASELINE_SWING_FAMILIES
INTRADAY_FAMILIES = ("ema_cross", "sma_cross", "macd", "rsi", "adx", "vwap", "orb", "RSI+EMA+VWAP")


def _bar_dt(bar: dict) -> datetime:
    return datetime.fromisoformat(str(bar["timestamp"]).replace("Z", "+00:00")).astimezone(UTC)


def _bar_ms(bar: dict) -> int:
    if "ts_ms" in bar and bar["ts_ms"] is not None:
        return int(bar["ts_ms"])
    return int(_bar_dt(bar).timestamp() * 1000)


def _load_all_bars(db_path: Path, symbol: str, horizon: str, interval: str) -> list[dict]:
    end = datetime(2026, 12, 31, tzinfo=UTC)
    start = datetime(2014, 1, 1, tzinfo=UTC) if interval == "1d" else datetime(2026, 1, 1, tzinfo=UTC)
    loaded = asyncio.run(horizons.load_bars(symbol, horizon, interval, start=start, end=end, db_path=db_path, fetch=False))
    bars = loaded.get("bars") or []
    for b in bars:
        if "ts_ms" not in b:
            b["ts_ms"] = _bar_ms(b)
    return bars


def _split_bars(bars: list[dict], cutoff: datetime) -> tuple[list[dict], list[dict], int]:
    cutoff_ms = int(cutoff.timestamp() * 1000)
    dev = [b for b in bars if b["ts_ms"] < cutoff_ms]
    hold_idx = next((i for i, b in enumerate(bars) if b["ts_ms"] >= cutoff_ms), len(bars))
    return dev, bars[hold_idx:], hold_idx


def _sessions_count(bars: list[dict]) -> int:
    return len({_bar_dt(b).date() for b in bars})


def _years_span(bars: list[dict]) -> float:
    if len(bars) < 2:
        return 0.0
    return max(1 / 252.0, (bars[-1]["ts_ms"] - bars[0]["ts_ms"]) / (1000.0 * 86400.0 * 365.25))


def _evaluate_holdout_family(symbol: str, horizon: str, interval: str, full_bars: list[dict],
                             holdout_start: int, family: str, chosen_params: dict,
                             chosen_exit: dict | None, cost_profile: cost_mod.CostProfile) -> dict | None:
    """Run a dev-chosen (family, params, exit_profile) strictly on reserved unseen holdout bars.

    Warmup uses bars[:holdout_start] causally via backtest.simulate_bars' native ``trade_from``;
    no trades, fills, or selections ever touch holdout data during training.
    """
    if holdout_start >= len(full_bars) - 5:
        return None
    req = horizons.horizon_request(
        symbol, horizon, interval,
        cost_profile=cost_profile,
        starting_equity=STARTING_PER_SYMBOL,
        allow_short=False,
    )
    plan = {
        "primary": family,
        "settings": {family: chosen_params or {}},
        "exit_profile": chosen_exit,
        "trade_from": holdout_start,
    }
    run = backtest.simulate_bars(full_bars, req, plan)
    hold_bars = full_bars[holdout_start:]
    trades = run["trades"]
    equities = [STARTING_PER_SYMBOL] + [pt["equity"] for pt in run["curve"]]
    total_costs = sum(run["totals"].values())
    n_sub = max(1, min(8, _sessions_count(hold_bars) // 60)) if interval == "1d" else max(1, min(4, _sessions_count(hold_bars) // 10))
    fold_net = []
    step = max(1, len(hold_bars) // n_sub)
    for k in range(n_sub):
        lo = hold_bars[k * step]["ts_ms"]
        hi = hold_bars[min(len(hold_bars) - 1, (k + 1) * step - 1)]["ts_ms"]
        sub_pnl = sum(
            float(t["net_pnl"]) for t in trades
            if lo <= int(datetime.fromisoformat(str(t["exit_time"]).replace("Z", "+00:00")).timestamp() * 1000) <= hi
        )
        fold_net.append(sub_pnl)
    metrics = scorecard.oos_metrics(
        trades, equities,
        starting_equity=STARTING_PER_SYMBOL,
        interval_minutes=horizons.INTERVAL_MINUTES[interval],
        total_costs=total_costs,
        tax_rate=tax.DEFAULT_TAX_RATE,
        fold_net=fold_net,
        trials=1,
    )
    bm = scorecard.buy_hold_benchmark(
        symbol=symbol, horizon=horizon, oos_bars=hold_bars,
        oos_trades=trades, starting_equity=STARTING_PER_SYMBOL,
        cost_profile=cost_profile.to_dict(),
        strategy_net_after_tax=metrics["net_pnl_after_tax"],
        tax_rate=tax.DEFAULT_TAX_RATE,
    )
    return {
        "symbol": symbol,
        "family": family,
        "metrics": metrics,
        "trades": trades,
        "total_costs": total_costs,
        "exposure_pct": (bm or {}).get("time_in_market_pct"),
        "buy_hold_return_pct": (bm or {}).get("buy_hold_after_tax_return_pct"),
    }


def _aggregate_family(rows: list[dict], *, years: float, sessions: int, bars: int) -> dict:
    if not rows:
        return {}
    all_trades = []
    net_sum = 0.0
    net_at_sum = 0.0
    gross_abs = 0.0
    total_costs = 0.0
    trade_total = 0
    max_dds = []
    pfs = []
    exp_rs = []
    cost_drags = []
    sharpes = []
    sortinos = []
    exposures = []
    bh_returns = []
    folds_pos = 0
    folds_tot = 0
    passed = 0
    for r in rows:
        m = r["metrics"]
        net_sum += m["net_pnl"] or 0.0
        net_at_sum += m["net_pnl_after_tax"] or 0.0
        trade_total += int(m.get("trades") or 0)
        if m.get("max_drawdown_pct") is not None:
            max_dds.append(m["max_drawdown_pct"])
        if m.get("profit_factor") is not None and math.isfinite(m["profit_factor"]):
            pfs.append(m["profit_factor"])
        if m.get("expectancy_r") is not None and math.isfinite(m["expectancy_r"]):
            exp_rs.append(m["expectancy_r"])
        if m.get("cost_drag_pct") is not None and math.isfinite(m["cost_drag_pct"]):
            cost_drags.append(m["cost_drag_pct"])
        if m.get("sharpe") is not None and math.isfinite(m["sharpe"]):
            sharpes.append(m["sharpe"])
        if m.get("sortino") is not None and math.isfinite(m["sortino"]):
            sortinos.append(m["sortino"])
        if r.get("exposure_pct") is not None:
            exposures.append(r["exposure_pct"])
        if r.get("buy_hold_return_pct") is not None:
            bh_returns.append(r["buy_hold_return_pct"])
        folds_pos += m.get("folds_positive", 0)
        folds_tot += m.get("folds_total", 0)
        if r.get("passed"):
            passed += 1
        total_costs += r.get("total_costs", 0.0)
        for t in r.get("trades", ()):
            all_trades.append(t)
            gross_abs += abs(float(t.get("gross_pnl", 0.0)))
    if all_trades:
        wins = [float(t["net_pnl"]) for t in all_trades if float(t["net_pnl"]) > 0]
        losses = [float(t["net_pnl"]) for t in all_trades if float(t["net_pnl"]) < 0]
        r_vals = [float(t["r_multiple"]) for t in all_trades if t.get("r_multiple") is not None]
        pf = round(sum(wins) / -sum(losses), 3) if losses else (99.0 if wins else 0.0)
        exp_r = round(mean(r_vals), 4) if r_vals else 0.0
        cost_drag = round(100.0 * total_costs / gross_abs, 2) if gross_abs > 0 else 0.0
        trades_n = len(all_trades)
    else:
        pf = round(mean(pfs), 3) if pfs else 0.0
        exp_r = round(mean(exp_rs), 4) if exp_rs else 0.0
        cost_drag = round(mean(cost_drags), 2) if cost_drags else 0.0
        trades_n = trade_total
    return {
        "symbols": len(rows),
        "passed": passed,
        "sessions": sessions,
        "bars": bars,
        "folds_positive": folds_pos,
        "folds_total": folds_tot,
        "trades": trades_n,
        "trades_per_year": round(trades_n / max(0.05, years), 1),
        "net_pnl": round(net_sum, 2),
        "net_pnl_after_tax": round(net_at_sum, 2),
        "cost_drag_pct": cost_drag,
        "max_drawdown_pct": round(max(max_dds), 2) if max_dds else 0.0,
        "avg_drawdown_pct": round(mean(max_dds), 2) if max_dds else 0.0,
        "profit_factor": pf,
        "expectancy_r": exp_r,
        "sharpe": round(mean(sharpes), 3) if sharpes else None,
        "sortino": round(mean(sortinos), 3) if sortinos else None,
        "exposure_pct": round(mean(exposures), 2) if exposures else None,
        "avg_buy_hold_after_tax_pct": round(mean(bh_returns), 2) if bh_returns else None,
    }


def _simulate_portfolio_process(
    symbol_bars: dict[str, list[dict]],
    *,
    horizon: str,
    interval: str,
    start_idx_by_sym: dict[str, int],
    selected_by_sym: dict[str, list[dict]],
    risk_level: str,
    proposed: bool,
    cost_profiles: dict[str, cost_mod.CostProfile],
    include_overlap_proxies: bool = False,
) -> dict:
    """Chronological bar-by-bar portfolio simulation comparing Baseline vs Proposed automation."""
    rp = risk.risk_profile(risk_level)
    spec = horizons.get_horizon(horizon)
    interval_min = horizons.INTERVAL_MINUTES[interval]

    work_bars = dict(symbol_bars)
    work_start = dict(start_idx_by_sym)
    work_selected = dict(selected_by_sym)
    work_costs = dict(cost_profiles)

    if include_overlap_proxies:
        for src, proxy in (("QQQ", "QQQM"), ("SPY", "VOO")):
            if src in work_bars:
                work_bars[proxy] = work_bars[src]
                work_start[proxy] = work_start[src]
                work_selected[proxy] = work_selected[src]
                base_c = work_costs[src]
                work_costs[proxy] = cost_mod.CostProfile(
                    symbol=proxy,
                    half_spread_bps=base_c.half_spread_bps + 3.0,
                    slippage_bps=base_c.slippage_bps + 1.0,
                    source="override",
                )

    symbols = sorted(work_bars.keys())
    precomp = {}
    for sym in symbols:
        bars = work_bars[sym]
        atrs = backtest.atr_series(bars, 14)
        regs = backtest.regime_series(bars)
        active_specs = work_selected.get(sym, []) if proposed else [
            {"family": "ema_cross", "params": {"ema_cross": {"short": 9, "long": 21}},
             "exit_profile": exits.default_profile(horizon).to_dict()}
        ]
        strat_sigs = {}
        for item in active_specs:
            fam = item["family"]
            _, _, votes = backtest.signal_series(fam, bars, item.get("params") or {})
            strat_sigs[fam] = votes
        precomp[sym] = {
            "bars": bars,
            "atrs": atrs,
            "regs": regs,
            "active": active_specs,
            "sigs": strat_sigs,
            "ts_map": {b["ts_ms"]: idx for idx, b in enumerate(bars)},
        }

    all_ts = sorted({
        b["ts_ms"]
        for sym in symbols
        for b in work_bars[sym][work_start[sym]:]
    })
    if len(all_ts) < 2:
        return {}

    cash = PORTFOLIO_CAPITAL
    positions: dict[str, dict] = {}
    trades: list[dict] = []
    equities: list[float] = [PORTFOLIO_CAPITAL]
    bars_with_exposure = 0
    overlap_skips = 0
    risk_skips = 0
    cap_skips = 0
    symbol_notional: dict[str, float] = defaultdict(float)
    ai_calls = defaultdict(int)
    sessions_seen = set()
    last_close: dict[str, float] = {}

    for ts in all_ts:
        dt = datetime.fromtimestamp(ts / 1000, UTC)
        sess = dt.date()
        if sess not in sessions_seen:
            sessions_seen.add(sess)
            if proposed:
                for sym in symbols:
                    idx = precomp[sym]["ts_map"].get(ts)
                    if idx is not None and idx > 0:
                        reg_now = precomp[sym]["regs"][idx]
                        reg_prev = precomp[sym]["regs"][idx - 1]
                        if reg_now != reg_prev or len(sessions_seen) == 1:
                            ai_calls[("deepseek", "strategy_check")] += 1
                            if reg_now != reg_prev:
                                ai_calls[("openai", "strategy_pick")] += 1
            else:
                ai_calls[("deepseek", "strategy_check")] += len(symbols)
                ai_calls[("openai", "strategy_pick")] += len(symbols)

        # 1. OPEN OF BAR: Execute causal entries decided on previous completed bar at THIS bar's open,
        # using ONLY cash and position slots available BEFORE any intrabar high/low/close exits on this bar.
        mtm_equity = cash + sum(
            (precomp[s]["bars"][precomp[s]["ts_map"][ts]]["open"] if ts in precomp[s]["ts_map"] else last_close.get(s, p["raw_entry"])) * p["shares"]
            for s, p in positions.items()
        )
        max_pos = rp.max_positions_cap if proposed else pa.MAX_OPEN_POSITIONS
        max_pos_pct = rp.max_position_pct_cap if proposed else float(pa.MAX_POSITION_PCT)
        ordered_syms = sorted(symbols, key=lambda s: (work_costs[s].half_spread_bps, s)) if proposed else symbols

        for sym in ordered_syms:
            if sym in positions:
                continue
            idx = precomp[sym]["ts_map"].get(ts)
            if idx is None or idx < 2:
                continue
            active_specs = precomp[sym]["active"]
            if not active_specs:
                continue
            bar = precomp[sym]["bars"][idx]
            prev_idx = idx - 1
            atr_prev = precomp[sym]["atrs"][prev_idx]
            if atr_prev is None or atr_prev <= 0:
                continue

            edges, states, regimes, active_names = {}, {}, {}, []
            for item in active_specs:
                fam = item["family"]
                active_names.append(fam)
                s_series = precomp[sym]["sigs"][fam]
                cur_s, prev_s = s_series[prev_idx], s_series[prev_idx - 1]
                edges[fam] = "up" if (cur_s == 1 and prev_s != 1) else ("down" if (cur_s == -1 and prev_s != -1) else None)
                states[fam] = cur_s
                regimes[fam] = precomp[sym]["regs"][prev_idx]

            dec = (pa.auto_decision(edges, active_names, states=states, regimes=regimes, risk_level=risk_level)
                   if proposed else pa.auto_decision(edges, active_names))
            if dec["direction"] != "up":
                if dec.get("skip_category") in ("opposing_active_state", "unfavorable_regime", "insufficient_confirmation"):
                    risk_skips += 1
                continue
            if len(positions) >= max_pos:
                cap_skips += 1
                continue
            if proposed and ticker_ranking.overlap_with_held(sym, positions.keys()):
                overlap_skips += 1
                continue

            chosen_fam = dec["fired"][0]
            chosen_spec = next(i for i in active_specs if i["family"] == chosen_fam)
            base_prof = exits.ExitProfile.from_dict(chosen_spec["exit_profile"]) if chosen_spec.get("exit_profile") else exits.default_profile(horizon)
            prof = exits.risk_adjusted_profile(base_prof, risk_level) if proposed else base_prof

            raw_entry = bar["open"]
            cp = work_costs[sym]
            delay_bps = (spec.exec_delay_ms / 1000.0) * 0.5
            cost_rate = (cp.half_spread_bps + cp.slippage_bps + delay_bps) / 10_000.0
            exec_entry = raw_entry * (1.0 + cost_rate)
            stop_dist = max(0.01, prof.stop_atr * atr_prev)
            slippage_unit = max(cp.min_half_spread, raw_entry * cost_rate)
            shares_by_risk = int(math.floor((mtm_equity * rp.risk_pct) / (stop_dist + slippage_unit)))
            shares_by_cap = int(math.floor(min(cash * 0.99, mtm_equity * max_pos_pct) / exec_entry))
            shares = min(shares_by_risk, shares_by_cap)
            if shares <= 0:
                continue

            ai_calls[("deepseek", "scanner_screen")] += 1
            ai_calls[("openai", "decision_review")] += 1
            entry_cost = slippage_unit * shares
            cash -= exec_entry * shares
            es = exits.open_state(prof, "long", raw_entry, shares, atr_prev)
            positions[sym] = {
                "shares": shares, "raw_entry": raw_entry, "exec_entry": exec_entry,
                "entry_cost": entry_cost, "risk_per_share": stop_dist, "profile": prof,
                "state": es, "strategy": chosen_fam, "entry_ts": ts, "bars_held": 0,
            }

        # 2. INTRABAR HIGH/LOW & CLOSE: Evaluate exits on ALL open positions (including those opened at
        # this bar's open, so newly opened positions never miss entry-bar stop/target/session-close rules).
        for sym in list(positions.keys()):
            idx = precomp[sym]["ts_map"].get(ts)
            if idx is None:
                continue
            bar = precomp[sym]["bars"][idx]
            pos = positions[sym]
            pos["bars_held"] += 1
            cp = work_costs[sym]
            cost_rate = (cp.half_spread_bps + cp.slippage_bps) / 10_000.0
            state = pos["state"]
            prof = pos["profile"]
            atr_val = precomp[sym]["atrs"][idx]

            next_bar = precomp[sym]["bars"][idx + 1] if idx + 1 < len(precomp[sym]["bars"]) else None
            is_last_in_sess = next_bar is None or _bar_dt(next_bar).date() != sess
            sig_flipped = False
            if prof.signal_reversal and idx > 0:
                sigs = precomp[sym]["sigs"].get(pos["strategy"])
                if sigs and sigs[idx] == -1 and sigs[idx - 1] != -1:
                    sig_flipped = True
            ctx = exits.ExitContext(
                now=dt,
                atr=atr_val,
                signal_flipped=sig_flipped,
                session_close=dt if (is_last_in_sess and prof.flatten == "session_close") else None,
                cost_allowance_per_unit=pos["raw_entry"] * cost_rate * 2.0,
            )
            actions, new_state = exits.step(prof, state, bar, ctx)
            pos["state"] = new_state

            closed_all = False
            for act in actions:
                if act.kind in ("reduce", "exit") and act.quantity and act.quantity > 0:
                    qty_closed = min(pos["shares"], float(act.quantity))
                    exit_price = float(act.price or bar["close"])
                    exec_exit = exit_price * (1.0 - cost_rate)
                    gross = (exit_price - pos["raw_entry"]) * qty_closed
                    exit_cost = max(cp.min_half_spread, exit_price * cost_rate) * qty_closed
                    alloc_entry_cost = pos["entry_cost"] * (qty_closed / max(1e-9, pos["shares"]))
                    net = (exec_exit - pos["exec_entry"]) * qty_closed
                    risk_dollars = max(1e-6, pos["risk_per_share"] * qty_closed)
                    cash += exec_exit * qty_closed
                    pos["shares"] -= qty_closed
                    pos["entry_cost"] -= alloc_entry_cost
                    trades.append({
                        "symbol": sym, "strategy": pos["strategy"], "bars_held": pos["bars_held"],
                        "shares": qty_closed, "gross_pnl": gross, "total_cost": alloc_entry_cost + exit_cost,
                        "net_pnl": net, "r_multiple": net / risk_dollars, "reason": act.reason,
                    })
                    symbol_notional[sym] += pos["exec_entry"] * qty_closed
                    if act.kind == "exit" or pos["shares"] <= 1e-6:
                        closed_all = True
            if closed_all:
                del positions[sym]
            elif proposed and pos["bars_held"] in (2, 5):
                ai_calls[("openai", "profit_target")] += 1

        for sym in symbols:
            idx = precomp[sym]["ts_map"].get(ts)
            if idx is not None:
                last_close[sym] = precomp[sym]["bars"][idx]["close"]
        eod_equity = cash + sum(last_close.get(s, p["raw_entry"]) * p["shares"] for s, p in positions.items())
        equities.append(eod_equity)
        if positions:
            bars_with_exposure += 1

    # Close remaining positions at final bar for clean accounting.
    for sym, pos in list(positions.items()):
        exit_price = last_close.get(sym, pos["raw_entry"])
        cp = work_costs[sym]
        cost_rate = (cp.half_spread_bps + cp.slippage_bps) / 10_000.0
        exec_exit = exit_price * (1.0 - cost_rate)
        gross = (exit_price - pos["raw_entry"]) * pos["shares"]
        exit_cost = max(cp.min_half_spread, exit_price * cost_rate) * pos["shares"]
        net = (exec_exit - pos["exec_entry"]) * pos["shares"]
        risk_dollars = max(1e-6, pos["risk_per_share"] * pos["shares"])
        cash += exec_exit * pos["shares"]
        trades.append({
            "symbol": sym, "strategy": pos["strategy"], "bars_held": pos["bars_held"],
            "shares": pos["shares"], "gross_pnl": gross, "total_cost": pos["entry_cost"] + exit_cost,
            "net_pnl": net, "r_multiple": net / risk_dollars, "reason": "period_end",
        })
        symbol_notional[sym] += pos["exec_entry"] * pos["shares"]
        del positions[sym]

    n_sessions = len(sessions_seen)
    scans_per_session = 78 if interval in ("5m", "15m", "1h") else 1
    ai_calls[("deepseek", "rapid_scan")] += int(round(n_sessions * scans_per_session * (0.55 if proposed else 1.0)))

    token_profile = {
        ("deepseek", "rapid_scan"): (ai_router.TASKS["rapid_scan"].model(ai_router.DEEPSEEK), 4500, 600),
        ("deepseek", "strategy_check"): (ai_router.TASKS["strategy_check"].model(ai_router.DEEPSEEK), 1800, 350),
        ("deepseek", "scanner_screen"): (ai_router.TASKS["scanner_screen"].model(ai_router.DEEPSEEK), 1200, 180),
        ("openai", "strategy_pick"): (ai_router.TASKS["strategy_pick"].model(ai_router.OPENAI), 2200, 450),
        ("openai", "decision_review"): (ai_router.TASKS["profit_target"].model(ai_router.OPENAI), 1600, 260),
        ("openai", "profit_target"): (ai_router.TASKS["profit_target"].model(ai_router.OPENAI), 1100, 180),
    }
    est_ai_cost = 0.0
    calls_by_task = {}
    for (prov, task), count in sorted(ai_calls.items()):
        model, inp, out = token_profile[(prov, task)]
        cost = count * ai_router.estimate_cost(model, ai_router.Usage(inp, out))
        est_ai_cost += cost
        calls_by_task[f"{prov}:{task}"] = {"calls": count, "est_usd": round(cost, 4)}

    total_costs = sum(t["total_cost"] for t in trades)
    gross_abs = sum(abs(t["gross_pnl"]) for t in trades)
    pnls = [t["net_pnl"] for t in trades]
    taxed = tax.after_tax(pnls, tax.DEFAULT_TAX_RATE)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    r_vals = [t["r_multiple"] for t in trades if t.get("r_multiple") is not None]
    _, max_dd = backtest.max_drawdown(equities)
    sharpe, sortino = backtest.ratio_metrics(equities, backtest.periods_per_year(interval_min)) if len(equities) > 2 else (None, None)

    total_notional = sum(symbol_notional.values())
    shares_notional = [v / total_notional for v in symbol_notional.values()] if total_notional > 0 else []
    hhi = round(sum(s * s for s in shares_notional), 4) if shares_notional else 0.0
    top_sym_share = round(max(shares_notional) * 100.0, 1) if shares_notional else 0.0
    years = max(1 / 252.0, (all_ts[-1] - all_ts[0]) / (1000.0 * 86400.0 * 365.25))

    return {
        "sessions": n_sessions,
        "bars": len(all_ts),
        "trades": len(trades),
        "trades_per_year": round(len(trades) / years, 1),
        "net_pnl": round(taxed["net"], 2),
        "net_pnl_after_tax": round(taxed["after_tax"], 2),
        "return_pct": round(taxed["net"] / PORTFOLIO_CAPITAL * 100.0, 2),
        "cost_drag_pct": round(100.0 * total_costs / gross_abs, 2) if gross_abs > 0 else 0.0,
        "max_drawdown_pct": round(max_dd, 2) if math.isfinite(max_dd) else 0.0,
        "profit_factor": round(sum(wins) / -sum(losses), 3) if losses else (99.0 if wins else 0.0),
        "expectancy_r": round(mean(r_vals), 4) if r_vals else 0.0,
        "sharpe": round(sharpe, 3) if sharpe is not None and math.isfinite(sharpe) else None,
        "sortino": round(sortino, 3) if sortino is not None and math.isfinite(sortino) else None,
        "exposure_pct": round(100.0 * bars_with_exposure / max(1, len(all_ts)), 2),
        "concentration_hhi": hhi,
        "top_symbol_share_pct": top_sym_share,
        "overlap_skips": overlap_skips,
        "risk_skips": risk_skips,
        "cap_skips": cap_skips,
        "ai_calls_total": sum(ai_calls.values()),
        "ai_calls_by_task": calls_by_task,
        "estimated_ai_cost_usd": round(est_ai_cost, 4),
    }


def run_benchmark(db_path: Path = DEFAULT_DB_PATH) -> dict:
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "symbols": list(SYMBOLS),
        "splits": {f"{h}_{i}": dt.isoformat() for (h, i), dt in SPLITS.items()},
        "individual_families": {},
        "portfolio_process": {},
        "overlap_stress_test": {},
    }
    cost_profiles = {sym: cost_mod.profile_for(sym, "default") for sym in SYMBOLS}

    for (horizon, interval), cutoff in SPLITS.items():
        key = f"{horizon}_{interval}"
        families = PROPOSED_SWING_FAMILIES if horizon == "swing" else INTRADAY_FAMILIES
        symbol_bars, dev_bars_map, holdout_start_map = {}, {}, {}
        for sym in SYMBOLS:
            bars = _load_all_bars(db_path, sym, horizon, interval)
            if not bars:
                continue
            dev_b, _, hold_idx = _split_bars(bars, cutoff)
            symbol_bars[sym] = bars
            dev_bars_map[sym] = dev_b
            holdout_start_map[sym] = hold_idx

        dev_sessions = max((_sessions_count(b) for b in dev_bars_map.values()), default=0)
        dev_bars_n = max((len(b) for b in dev_bars_map.values()), default=0)
        dev_years = max((_years_span(b) for b in dev_bars_map.values()), default=0.1)
        hold_bars_list = [symbol_bars[s][holdout_start_map[s]:] for s in symbol_bars]
        hold_sessions = max((_sessions_count(b) for b in hold_bars_list), default=0)
        hold_bars_n = max((len(b) for b in hold_bars_list), default=0)
        hold_years = max((_years_span(b) for b in hold_bars_list), default=0.1)

        # Run sweep.evaluate_series strictly on dev_bars per symbol (one call evaluates all families together!).
        dev_rows_by_fam: dict[str, list[dict]] = defaultdict(list)
        hold_rows_by_fam: dict[str, list[dict]] = defaultdict(list)
        dev_passing_by_sym: dict[str, list[dict]] = defaultdict(list)

        for sym in SYMBOLS:
            if sym not in symbol_bars or len(dev_bars_map[sym]) < 60:
                continue
            eval_out = sweep.evaluate_series(
                sym, horizon, interval, dev_bars_map[sym],
                families=families, cost_profile=cost_profiles[sym],
                starting_equity=STARTING_PER_SYMBOL,
            )
            for entry in eval_out:
                sc = entry["scorecard"]
                det = entry["detail"]
                fam = sc["strategy"]
                dev_trades = det.get("oos_trades") or []
                total_c = sum(float(t.get("total_cost", 0.0)) for t in dev_trades)
                dev_rows_by_fam[fam].append({
                    "symbol": sym, "metrics": sc["metrics"], "passed": sc["passed"],
                    "trades": dev_trades, "total_costs": total_c,
                    "exposure_pct": (sc.get("benchmark") or {}).get("time_in_market_pct"),
                })
                if sc["passed"]:
                    dev_passing_by_sym[sym].append({
                        "family": fam,
                        "group": indicators.strategy_group(fam),
                        "params": sc.get("params") or {},
                        "exit_profile": sc.get("exit_profile"),
                        "expectancy": sc["metrics"].get("expectancy_r") or 0.0,
                        "net_after_tax": sc["metrics"].get("net_pnl_after_tax") or 0.0,
                    })
                res_hold = _evaluate_holdout_family(
                    sym, horizon, interval, symbol_bars[sym], holdout_start_map[sym],
                    fam, sc.get("params") or {}, sc.get("exit_profile"), cost_profiles[sym],
                )
                if res_hold:
                    hold_rows_by_fam[fam].append(res_hold)

            # Also evaluate baseline static ORB (15/30 bars) on intraday/scalp for exact before/after proof!
            if horizon != "swing":
                with patch.dict(sweep._ORB_VARIANTS_BY_INTERVAL, {}, clear=True):
                    orb_old = sweep.evaluate_series(
                        sym, horizon, interval, dev_bars_map[sym],
                        families=("orb",), cost_profile=cost_profiles[sym],
                        starting_equity=STARTING_PER_SYMBOL,
                    )
                for entry in orb_old:
                    sc = entry["scorecard"]
                    det = entry["detail"]
                    dev_trades = det.get("oos_trades") or []
                    dev_rows_by_fam["orb_baseline_static"].append({
                        "symbol": sym, "metrics": sc["metrics"], "passed": sc["passed"],
                        "trades": dev_trades, "total_costs": sum(float(t.get("total_cost", 0.0)) for t in dev_trades),
                        "exposure_pct": (sc.get("benchmark") or {}).get("time_in_market_pct"),
                    })
                    res_hold = _evaluate_holdout_family(
                        sym, horizon, interval, symbol_bars[sym], holdout_start_map[sym],
                        "orb", sc.get("params") or {}, sc.get("exit_profile"), cost_profiles[sym],
                    )
                    if res_hold:
                        hold_rows_by_fam["orb_baseline_static"].append(res_hold)

        fam_report = {}
        for fam in list(families) + (["orb_baseline_static"] if horizon != "swing" else []):
            fam_report[fam] = {
                "dev": _aggregate_family(dev_rows_by_fam.get(fam, []), years=dev_years, sessions=dev_sessions, bars=dev_bars_n),
                "holdout": _aggregate_family(hold_rows_by_fam.get(fam, []), years=hold_years, sessions=hold_sessions, bars=hold_bars_n),
            }
        report["individual_families"][key] = fam_report

        # Undiversified top-1 baseline Auto vs Diversified top-2 Proposed Auto strictly from dev results!
        selected_baseline_auto: dict[str, list[dict]] = {}
        selected_proposed: dict[str, list[dict]] = {}
        for sym in SYMBOLS:
            cands = sorted(dev_passing_by_sym.get(sym, []),
                           key=lambda c: (-c["expectancy"], -c["net_after_tax"], c["family"]))
            selected_baseline_auto[sym] = cands[:1]
            chosen, seen_groups = [], set()
            for c in cands:
                if c["group"] not in seen_groups:
                    chosen.append(c)
                    seen_groups.add(c["group"])
                if len(chosen) >= 2:
                    break
            if len(chosen) < 2:
                for c in cands:
                    if c not in chosen:
                        chosen.append(c)
                    if len(chosen) >= 2:
                        break
            selected_proposed[sym] = chosen

        proc_holdout, proc_dev, proc_final_year = {}, {}, {}
        dev_start_map = {
            sym: min(max(60, 220 if interval == "1d" else 80), max(0, len(dev_bars_map[sym]) - 20))
            for sym in symbol_bars
        }
        final_year_ms = int(SWING_FINAL_YEAR_START.timestamp() * 1000)
        final_year_start_map = {
            sym: next((i for i, b in enumerate(symbol_bars[sym]) if b["ts_ms"] >= final_year_ms), len(symbol_bars[sym]))
            for sym in symbol_bars
        }
        for level in ("conservative", "balanced", "aggressive"):
            proc_holdout[level] = {
                "baseline_fixed": _simulate_portfolio_process(
                    symbol_bars, horizon=horizon, interval=interval,
                    start_idx_by_sym=holdout_start_map, selected_by_sym=selected_proposed,
                    risk_level=level, proposed=False, cost_profiles=cost_profiles,
                ),
                "baseline_auto_top1": _simulate_portfolio_process(
                    symbol_bars, horizon=horizon, interval=interval,
                    start_idx_by_sym=holdout_start_map, selected_by_sym=selected_baseline_auto,
                    risk_level=level, proposed=True, cost_profiles=cost_profiles,
                ),
                "proposed": _simulate_portfolio_process(
                    symbol_bars, horizon=horizon, interval=interval,
                    start_idx_by_sym=holdout_start_map, selected_by_sym=selected_proposed,
                    risk_level=level, proposed=True, cost_profiles=cost_profiles,
                ),
            }
            if horizon == "swing":
                proc_dev[level] = {
                    "baseline_fixed": _simulate_portfolio_process(
                        dev_bars_map, horizon=horizon, interval=interval,
                        start_idx_by_sym=dev_start_map, selected_by_sym=selected_proposed,
                        risk_level=level, proposed=False, cost_profiles=cost_profiles,
                    ),
                    "proposed": _simulate_portfolio_process(
                        dev_bars_map, horizon=horizon, interval=interval,
                        start_idx_by_sym=dev_start_map, selected_by_sym=selected_proposed,
                        risk_level=level, proposed=True, cost_profiles=cost_profiles,
                    ),
                }
                proc_final_year[level] = {
                    "baseline_fixed": _simulate_portfolio_process(
                        symbol_bars, horizon=horizon, interval=interval,
                        start_idx_by_sym=final_year_start_map, selected_by_sym=selected_proposed,
                        risk_level=level, proposed=False, cost_profiles=cost_profiles,
                    ),
                    "baseline_auto_top1": _simulate_portfolio_process(
                        symbol_bars, horizon=horizon, interval=interval,
                        start_idx_by_sym=final_year_start_map, selected_by_sym=selected_baseline_auto,
                        risk_level=level, proposed=True, cost_profiles=cost_profiles,
                    ),
                    "proposed": _simulate_portfolio_process(
                        symbol_bars, horizon=horizon, interval=interval,
                        start_idx_by_sym=final_year_start_map, selected_by_sym=selected_proposed,
                        risk_level=level, proposed=True, cost_profiles=cost_profiles,
                    ),
                }
        report["portfolio_process"][key] = {
            "selected_from_dev": {sym: [c["family"] for c in lst] for sym, lst in selected_proposed.items()},
            "dev": proc_dev,
            "validation": proc_holdout,
            "final_year_2026": proc_final_year,
        }

        if horizon == "swing":
            report["overlap_stress_test"][key] = {
                "baseline_with_proxies": _simulate_portfolio_process(
                    symbol_bars, horizon=horizon, interval=interval,
                    start_idx_by_sym=holdout_start_map, selected_by_sym=selected_proposed,
                    risk_level="balanced", proposed=False, cost_profiles=cost_profiles,
                    include_overlap_proxies=True,
                ),
                "proposed_with_proxies": _simulate_portfolio_process(
                    symbol_bars, horizon=horizon, interval=interval,
                    start_idx_by_sym=holdout_start_map, selected_by_sym=selected_proposed,
                    risk_level="balanced", proposed=True, cost_profiles=cost_profiles,
                    include_overlap_proxies=True,
                ),
            }

    return report


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2))
