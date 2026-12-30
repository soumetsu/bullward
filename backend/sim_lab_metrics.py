"""Run attribution and comparisons. Independent windows never form a portfolio."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import lru_cache
import json
from statistics import mean

from .backtest import daily_ratio_metrics, max_drawdown
from .timeframes import session_bounds


@lru_cache(maxsize=128)
def sessions(start, end):
    return tuple(day for n in range((end - start).days + 1)
                 if session_bounds(day := start + timedelta(days=n)))


def _profit_factor(won, lost):
    return round(won / lost, 3) if lost else None


def _attribution(trades):
    entries = {}
    for t in trades:
        item = entries.setdefault(t["entry_id"], {
            "symbol": t["symbol"], "playbook": t["playbook"], "regime": t["regime"], "cluster": t["cluster"],
            "net_pnl": 0., "gross_pnl": 0., "trading_costs": 0., "dividend": 0., "risk_dollars": 0.,
            "mfe_r": 0., "mae_r": 0., "holding_minutes": 0., "trims": 0})
        item["net_pnl"] += t["realized_pnl"]
        for key in ("gross_pnl", "trading_costs", "dividend", "risk_dollars"):
            item[key] += t[key]
        for key in ("mfe_r", "mae_r", "holding_minutes"):
            item[key] = max(item[key], t[key])
        item["trims"] += int(t["is_trim"])
    for e in entries.values():
        minutes = e["holding_minutes"]
        e["holding_period"] = ("under_1h" if minutes < 60 else "under_1d" if minutes < 1440
                               else "1_to_5d" if minutes <= 7200 else "over_5d")
        e["r"] = e["net_pnl"] / e["risk_dollars"]
    return list(entries.values())


def _group(entries, key):
    groups = defaultdict(list)
    for e in entries:
        groups[e[key]].append(e)
    out = []
    for name, members in groups.items():
        wins = sum(e["net_pnl"] > 0 for e in members)
        out.append({key: name, "trades": len(members), "wins": wins,
                    "trims": sum(e["trims"] for e in members),
                    "win_rate": round(100 * wins / len(members), 2),
                    "expectancy_r": round(mean(e["r"] for e in members), 3),
                    "avg_holding_minutes": round(mean(e["holding_minutes"] for e in members), 1),
                    **{k: round(sum(e[k] for e in members), 4)
                       for k in ("net_pnl", "gross_pnl", "trading_costs", "dividend")}})
    return sorted(out, key=lambda x: -x["net_pnl"])


def run_metrics(book, initial, curve, daily, exposure, errors, *, modeled, variant, ai_vetoes, peak):
    from . import benchmark
    report = benchmark.report(daily, initial, coverage_errors=sorted(errors), forward=False)
    spy = report.get("spy_return_pct")
    values = [c["equity"] for c in curve]
    net = values[-1] - initial
    ret = 100 * net / initial
    costs = sum(book.costs.values())
    gross = net + costs
    _, dd = max_drawdown([initial, *values])
    ratios = daily_ratio_metrics([r["equity"] for r in daily], initial) if len(daily) >= 5 else {}
    entries = _attribution(book.trades)
    wins = [e["net_pnl"] for e in entries if e["net_pnl"] > 0]
    losses = [-e["net_pnl"] for e in entries if e["net_pnl"] < 0]
    trimmed = [t for t in book.trades if t["is_trim"]]
    return dict(
        starting_equity=round(initial, 2), ending_equity=round(values[-1], 2),
        net_pnl=round(net, 2), gross_pnl=round(gross, 4), total_costs=round(costs, 6),
        spread_cost=round(book.costs["spread"], 6), slippage_cost=round(book.costs["slippage"], 6),
        fees=round(book.costs["fees"], 6), ai_cost_usd=round(book.costs["ai"], 8),
        dividend_income=round(book.distributions, 6), dividend_receivable=round(sum(book.receivables.values()), 6),
        ending_cash=round(book.cash, 6), open_positions=len(book.lots),
        turnover_pct=round(100 * book.notional / mean(values), 3) if mean(values) > 0 else None,
        exposure_pct=round(100 * mean(exposure), 3), peak_equity=round(peak, 4),
        entry_skips=dict(book.skips), return_pct=round(ret, 4), spy_return_pct=spy,
        alpha_pct=round(ret - spy, 4) if spy is not None else None,
        max_drawdown_pct=round(dd, 3), cost_drag_pct=round(100 * costs / abs(gross), 2) if abs(gross) > 1e-6 else None,
        sharpe=ratios.get("daily_sharpe"), sortino=ratios.get("daily_sortino"),
        total_trades=len(entries), trimmed_trades=len(trimmed),
        trim_realized_pnl=round(sum(t["realized_pnl"] for t in trimmed), 2),
        full_exit_realized_pnl=round(sum(t["realized_pnl"] for t in book.trades if not t["is_trim"]), 2),
        entry_wins_usd=round(sum(wins), 8), entry_losses_usd=round(sum(losses), 8),
        profit_factor=_profit_factor(sum(wins), sum(losses)),
        win_rate=round(100 * len(wins) / len(entries), 2) if entries else None,
        expectancy_r=round(mean(e["r"] for e in entries), 3) if entries else None,
        avg_mfe_r=round(mean(e["mfe_r"] for e in entries), 3) if entries else None,
        avg_mae_r=round(mean(e["mae_r"] for e in entries), 3) if entries else None,
        ai_vetoes=ai_vetoes, ai_veto_accuracy=None, ai_lift_pnl=None,
        per_symbol=_group(entries, "symbol"), by_playbook=_group(entries, "playbook"),
        by_cluster=_group(entries, "cluster"), by_regime=_group(entries, "regime"),
        by_holding_period=_group(entries, "holding_period"),
        by_exit_reason=dict(Counter(t["exit_reason"] for t in book.trades)),
        modeled_options=modeled, research_only=True, variant=variant, benchmark=report,
        coverage_errors=sorted(errors))


def _range_report(items, spec):
    expected = sessions(date.fromisoformat(spec.get("start_date") or min(r["start_date"] for r in items)),
                        date.fromisoformat(spec.get("end_date") or max(r["end_date"] for r in items)))
    counts = Counter()
    for r in items:
        counts.update(sessions(date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])))
    missing = [str(day) for day in expected if not counts[day]]
    overlap = sum(n > 1 for n in counts.values())
    return dict(requested_sessions=len(expected), covered_sessions=len(expected) - len(missing),
                gap_sessions=len(missing), first_gap=missing[0] if missing else None,
                truncated=bool(expected and (not counts[expected[0]] or not counts[expected[-1]])),
                overlap_sessions=overlap, overlap=bool(overlap))


def summarize(runs, spec=None):
    """Summarize reset samples separately, pairing identical range and initial balance only."""
    spec = spec or {}
    groups = defaultdict(list)
    for r in runs:
        groups[r["variant"]].append(r)
    result = {"variants": {}, "total_runs": len(runs), "summary_version": 102,
              "continuous": spec.get("granularity") == "continuous"}
    paired = {}
    for var, items in groups.items():
        coverage = _range_report(items, spec)
        ms = [r.get("metrics") or json.loads(r.get("metrics_json") or "{}") for r in items]
        coverage["unverified"] = any("coverage_errors" not in m for m in ms)
        coverage["coverage_errors"] = sorted({s for m in ms for s in m.get("coverage_errors", ())})
        coverage["missing_sessions"] = sum(m.get("missing_sessions", 0) for m in ms)
        coverage["warmup_incomplete_runs"] = sum(bool(m.get("warmup_missing_sessions")) for m in ms)
        coverage["truncated"] |= any(m.get("truncated", False) for m in ms)
        coverage["ai_coverage_complete"] = all(m.get("ai_coverage_complete") is True for m in ms)
        pf = None
        if all("entry_wins_usd" in m for m in ms):
            pf = _profit_factor(sum(m["entry_wins_usd"] for m in ms), sum(m["entry_losses_usd"] for m in ms))
        pnls = [r["net_pnl"] for r in items]
        alphas = [r["alpha_pct"] for r in items if r["alpha_pct"] is not None]
        wins = sum(x > 0 for x in pnls)
        result["variants"][var] = dict(
            runs=len(items), positive_runs=wins, positive_run_pct=round(100 * wins / len(items), 2),
            total_net_pnl=pnls[0] if len(items) == 1 else None, avg_net_pnl=round(mean(pnls), 4),
            avg_return_pct=round(mean(r["return_pct"] for r in items), 4),
            avg_alpha_pct=round(mean(alphas), 4) if len(alphas) == len(items) else None,
            alpha_runs=len(alphas),
            pooled_profit_factor=pf, avg_profit_factor=None,
            worst_drawdown_pct=max(r["max_drawdown_pct"] or 0 for r in items),
            total_trades=sum(r["total_trades"] for r in items),
            trimmed_trades=sum(r["trimmed_trades"] for r in items),
            ai_vetoes=sum(r["ai_vetoes"] for r in items), coverage=coverage,
            benchmark=ms[0].get("benchmark") if len(items) == 1 else None)
        if var in ("non_ai", "ai"):
            for item, m in zip(items, ms):
                if "ai_cost_usd" in m and (var == "non_ai" or m.get("ai_coverage_complete") is True):
                    key = item["start_date"], item["end_date"], item["starting_equity"]
                    paired.setdefault(key, {})[var] = (item, m)
    if "ai" in groups and "non_ai" in groups:
        pairs = []
        for (start, end, _), matches in sorted(paired.items()):
            if len(matches) == 2:
                a, ai_metrics = matches["ai"]
                b, base_metrics = matches["non_ai"]
                # Stored P&L is rounded to cents. Preserve sub-cent API costs for matched pairs.
                delta = ai_metrics.get("net_pnl_usd", a["net_pnl"]) - base_metrics.get("net_pnl_usd", b["net_pnl"])
                pairs.append(dict(start_date=start, end_date=end, ai_run_id=a["id"], non_ai_run_id=b["id"],
                                  ai_lift_pnl=round(delta, 8), ai_cost_usd=ai_metrics["ai_cost_usd"]))
        complete = len(pairs) == len(groups["ai"]) == len(groups["non_ai"])
        result["paired_ai"] = dict(pairs=pairs, matched_runs=len(pairs), complete=complete,
                                   avg_lift_pnl=round(mean(p["ai_lift_pnl"] for p in pairs), 8) if complete else None)
    return result
