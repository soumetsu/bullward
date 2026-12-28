"""Deterministic multi-factor ticker ranking and overlapping exposure detection.

Pure Python (Tier-1/Tier-2 safe, zero LLM calls). Evaluates eligible instruments using:
- underlying liquidity (dollar volume and relative volume),
- execution spread (NBBO spread %),
- volatility band (ATR %),
- relative strength / signal momentum,
- catalyst / regime caution,
- existing portfolio & active-run exposure (canonical overlap groups + dynamic return correlation),
- option contract liquidity (spread, open interest, volume, bid/ask size, staleness) when options mode is active.

Skipping or excluding an overlapping candidate prevents redundant NEW entries only; it never disables management
or exits for an already open position.
"""

from collections import Counter, defaultdict
import math

from . import risk, universe

CORRELATION_OVERLAP_THRESHOLD = 0.90
MIN_CORRELATION_POINTS = 20
# Cluster limit (owner decision D6): at most MAX_PER_CLUSTER open positions whose daily returns move together, that is
# |r| >= CLUSTER_CORRELATION over the last CLUSTER_LOOKBACK_DAYS completed sessions (about one year) with at least
# MIN_CLUSTER_POINTS shared days. A pair without that history is linked when both sit in the same overlap group or the
# same curated group known to move together.
CLUSTER_CORRELATION = 0.70
CLUSTER_LOOKBACK_DAYS = 252
MIN_CLUSTER_POINTS = 60
MAX_PER_CLUSTER = 2
CORRELATED_CATEGORIES = frozenset({"precious_metals", "broad_market", "mag7"})

# Canonical overlapping exposure clusters: {group_key: (human_label, frozenset(symbols))}.
OVERLAP_GROUPS: dict[str, tuple[str, frozenset[str]]] = {
    "sp500": ("S&P 500", frozenset({
        "SPY", "VOO", "IVV", "SPLG", "SSO", "UPRO", "SPXL", "SH", "SDS", "SPXS",
    })),
    "nasdaq100": ("Nasdaq-100", frozenset({
        "QQQ", "QQQM", "TQQQ", "SQQQ", "QLD", "QID", "ONEQ",
    })),
    "russell2000": ("Russell 2000", frozenset({
        "IWM", "VTWO", "TNA", "TZA", "UWM", "RWM",
    })),
    "dow30": ("Dow 30", frozenset({
        "DIA", "UDOW", "SDOW", "DDM",
    })),
    "total_us": ("Total US Market", frozenset({
        "VTI", "ITOT", "SCHB", "SPTM",
    })),
    "gold": ("Gold", frozenset({
        "GLD", "GLDM", "IAU", "SGOL", "BAR",
    })),
    "silver": ("Silver", frozenset({
        "SLV", "SIVR", "PSLV",
    })),
    "treasury_long": ("Long US Treasuries", frozenset({
        "TLT", "VGLT", "SPTL", "TMF", "TMV", "TBT",
    })),
    "semiconductors_etf": ("Semiconductors ETF", frozenset({
        "SMH", "SOXX", "SOXL", "SOXS",
    })),
    "tech_sector": ("Technology ETF", frozenset({
        "XLK", "VGT", "FTEC", "IYW",
    })),
    "financials_sector": ("Financials ETF", frozenset({
        "XLF", "VFH", "IYF",
    })),
    "energy_sector": ("Energy ETF", frozenset({
        "XLE", "VDE", "IYE", "XOP",
    })),
    "biotech_sector": ("Biotech ETF", frozenset({
        "XBI", "IBB", "LABU", "LABD",
    })),
    "nvda_single": ("NVDA single-stock", frozenset({
        "NVDA", "NVDL", "NVDX", "NVDS", "NVD",
    })),
    "tsla_single": ("TSLA single-stock", frozenset({
        "TSLA", "TSLL", "TSLQ", "TSLT", "TSDD",
    })),
    "aapl_single": ("AAPL single-stock", frozenset({
        "AAPL", "AAPU", "AAPD",
    })),
    "msft_single": ("MSFT single-stock", frozenset({
        "MSFT", "MSFU", "MSFD",
    })),
    "amzn_single": ("AMZN single-stock", frozenset({
        "AMZN", "AMZU", "AMZD",
    })),
    "meta_single": ("META single-stock", frozenset({
        "META", "METU", "METD",
    })),
    "goog_single": ("Alphabet", frozenset({
        "GOOGL", "GOOG", "GGLL", "GGLS",
    })),
    "brk_single": ("Berkshire Hathaway", frozenset({
        "BRK.A", "BRK.B", "BRK-A", "BRK-B",
    })),
}

_SYMBOL_TO_GROUP: dict[str, tuple[str, str]] = {
    sym: (key, label)
    for key, (label, members) in OVERLAP_GROUPS.items()
    for sym in members
}


def _finite(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def overlap_group(symbol: str | None) -> tuple[str | None, str | None]:
    """Return (group_key, human_label) if symbol belongs to a canonical overlap cluster."""
    if not symbol:
        return None, None
    return _SYMBOL_TO_GROUP.get(str(symbol).upper(), (None, None))


def return_correlation(series_a, series_b, *, min_points: int = MIN_CORRELATION_POINTS) -> float | None:
    """Compute Pearson correlation over aligned (timestamp, return) pairs or equal-length float sequences."""
    if not series_a or not series_b:
        return None
    if isinstance(series_a, dict) and isinstance(series_b, dict):
        keys = sorted(set(series_a) & set(series_b))
        xs = [_finite(series_a[k]) for k in keys]
        ys = [_finite(series_b[k]) for k in keys]
        pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    elif (isinstance(series_a[0], (tuple, list)) and len(series_a[0]) == 2
          and isinstance(series_b[0], (tuple, list)) and len(series_b[0]) == 2):
        map_a = {t: _finite(v) for t, v in series_a}
        map_b = {t: _finite(v) for t, v in series_b}
        keys = sorted(set(map_a) & set(map_b))
        pairs = [(map_a[k], map_b[k]) for k in keys if map_a[k] is not None and map_b[k] is not None]
    else:
        limit = min(len(series_a), len(series_b))
        xs = [_finite(v) for v in series_a[-limit:]]
        ys = [_finite(v) for v in series_b[-limit:]]
        pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < min_points:
        return None
    n = len(pairs)
    mean_x = sum(x for x, _ in pairs) / n
    mean_y = sum(y for _, y in pairs) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    den_x = sum((x - mean_x) ** 2 for x, _ in pairs)
    den_y = sum((y - mean_y) ** 2 for _, y in pairs)
    if den_x <= 1e-18 or den_y <= 1e-18:
        return None
    corr = num / math.sqrt(den_x * den_y)
    return round(max(-1.0, min(1.0, corr)), 4)


def overlap_with_held(symbol: str, held_symbols, *, return_series=None,
                      correlation_threshold: float = CORRELATION_OVERLAP_THRESHOLD) -> dict | None:
    """Return overlap details if ``symbol`` duplicates an existing different held symbol, else None."""
    target = str(symbol or "").upper()
    if not target:
        return None
    held = sorted({str(s).upper() for s in (held_symbols or ()) if s and str(s).upper() != target})
    if not held:
        return None
    group_key, group_label = overlap_group(target)
    if group_key:
        for other in held:
            other_key, _ = overlap_group(other)
            if other_key == group_key:
                return {
                    "held_symbol": other,
                    "group": group_key,
                    "label": group_label,
                    "correlation": None,
                    "reason": (
                        f"Overlaps existing {other} exposure ({group_label}); "
                        "skipping redundant new entry."
                    ),
                }
    if return_series and target in return_series:
        best = None
        for other in held:
            if other not in return_series:
                continue
            corr = return_correlation(return_series[target], return_series[other])
            if corr is not None and corr >= correlation_threshold:
                if best is None or corr > best["correlation"]:
                    best = {
                        "held_symbol": other,
                        "group": f"corr:{min(target, other)}_{max(target, other)}",
                        "label": f"high correlation (r={corr:.2f})",
                        "correlation": corr,
                        "reason": (
                            f"Overlaps existing {other} exposure (return correlation {corr:.2f}); "
                            "skipping redundant new entry."
                        ),
                    }
        if best:
            return best
    return None


def _moves_together(a, b, return_series) -> bool:
    corr = return_correlation(return_series.get(a), return_series.get(b), min_points=MIN_CLUSTER_POINTS)
    if corr is not None:
        return abs(corr) >= CLUSTER_CORRELATION
    group = overlap_group(a)[0]
    category = universe.category_for(a)
    return bool(group and group == overlap_group(b)[0]) or (
        category in CORRELATED_CATEGORIES and category == universe.category_for(b))


def cluster_refusal(symbol: str, held_symbols, return_series=None, *, max_per_cluster: int = MAX_PER_CLUSTER) -> dict | None:
    """{"held", "reason"} when opening ``symbol`` would put more than ``max_per_cluster`` positions in one correlated
    cluster, else None. The cluster is every held symbol reachable from ``symbol`` through linked pairs, so a
    candidate that ties two separate positions together is counted with both. ``held_symbols`` names the underlying of
    each held instrument: shares and a call on one underlying are listed (and count) twice."""
    target, series = str(symbol or "").upper(), return_series or {}
    held = Counter(str(s).upper() for s in (held_symbols or ()) if s)
    rest = sorted(set(held) - {target})
    cluster, frontier = [target] if held[target] else [], [target]
    while frontier and rest:
        current = frontier.pop()
        linked = [other for other in rest if _moves_together(current, other, series)]
        rest = [other for other in rest if other not in linked]
        cluster.extend(linked)
        frontier.extend(linked)
    count = sum(held[name] for name in cluster)
    if count < max_per_cluster:
        return None
    cluster.sort()
    names = ", ".join(name if held[name] == 1 else f"{name} ({held[name]})" for name in cluster)
    return {"held": cluster, "reason": f"Already holding {count} positions correlated with {target} ({names}); "
                                       f"the limit is {max_per_cluster} per correlated group."}


def assess_option_liquidity(snapshot, *, limits: risk.LiquidityLimits = risk.OPTION_LIMITS, now=None) -> dict:
    """Evaluate option contract liquidity using the same Tier-1 thresholds as order gating.

    Accepts either a single option quote dict or a sequence of candidate option quotes for an
    underlying (picks the best passing contract, or the least-bad contract if none pass).
    """
    if snapshot is None:
        return {
            "status": "unverified",
            "passed": None,
            "score": 0.35,
            "spread_pct": None,
            "open_interest": None,
            "volume": None,
            "reasons": ["Option contract quotes unavailable."],
        }
    quotes = list(snapshot) if isinstance(snapshot, (list, tuple)) else [snapshot]
    quotes = [q for q in quotes if isinstance(q, dict)]
    if not quotes:
        return {
            "status": "unverified",
            "passed": None,
            "score": 0.35,
            "spread_pct": None,
            "open_interest": None,
            "volume": None,
            "reasons": ["Option contract quotes unavailable."],
        }

    # risk.LiquidityLimits stores max_spread_pct as a decimal fraction (e.g. 0.10 == 10%).
    max_spread_pct = limits.max_spread_pct * 100.0
    now_ms = int(now.timestamp() * 1000) if now is not None and hasattr(now, "timestamp") else None
    evaluated = []
    for quote in quotes:
        reasons = []
        delayed = bool(quote.get("delayed")) or (quote.get("delay") or 0) > 0
        if delayed:
            reasons.append("option quote is delayed")
        q_ms = _finite(quote.get("quote_time_ms") if quote.get("quote_time_ms") is not None else quote.get("time"))
        q_age_ms = _finite(quote.get("quote_age_ms"))
        if now_ms is not None and q_ms is not None and q_ms > 0:
            age_ms = now_ms - q_ms
            if age_ms > limits.max_quote_age_ms or age_ms < -limits.max_future_skew_ms:
                reasons.append("option quote is stale")
        elif q_age_ms is not None and (q_age_ms > limits.max_quote_age_ms or q_age_ms < -limits.max_future_skew_ms):
            reasons.append("option quote is stale")
        bid = _finite(quote.get("bid"))
        ask = _finite(quote.get("ask"))
        spread_pct = _finite(quote.get("spread_pct"))
        spread_abs = None
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            spread_abs = round(ask - bid, 4)
            if spread_pct is None:
                mid = (bid + ask) / 2.0
                spread_pct = round((ask - bid) / mid * 100.0, 3) if mid > 0 else None
        if spread_pct is None:
            reasons.append("missing live bid/ask")
        elif spread_pct > max_spread_pct:
            reasons.append(f"spread {spread_pct:.2f}% > {max_spread_pct:.1f}%")
        if spread_abs is not None and limits.max_spread_abs is not None and spread_abs > limits.max_spread_abs:
            reasons.append(f"spread ${spread_abs:.2f} > ${limits.max_spread_abs:.2f}")
        oi = _finite(quote.get("open_interest"))
        if oi is None or oi < limits.min_open_interest:
            reasons.append(f"open interest {int(oi) if oi is not None else 0} < {limits.min_open_interest}")
        vol = _finite(quote.get("volume"))
        if vol is None or vol < limits.min_volume:
            reasons.append(f"volume {int(vol) if vol is not None else 0} < {limits.min_volume}")
        bid_size = _finite(quote.get("bid_size"))
        ask_size = _finite(quote.get("ask_size"))
        if bid_size is not None and bid_size < limits.min_bid_size:
            reasons.append(f"bid size {int(bid_size)} < {limits.min_bid_size}")
        if ask_size is not None and ask_size < limits.min_ask_size:
            reasons.append(f"ask size {int(ask_size)} < {limits.min_ask_size}")

        passed = not reasons
        # Continuous quality score in [0, 1] rewarding tight spread, deep OI, strong volume and book size.
        spread_s = 0.0 if spread_pct is None else max(0.0, min(1.0, 1.0 - spread_pct / max(max_spread_pct, 1.0)))
        oi_s = 0.0 if not oi or oi <= 0 else min(1.0, math.log10(max(1.0, oi)) / 3.5)
        vol_s = 0.0 if not vol or vol <= 0 else min(1.0, math.log10(max(1.0, vol)) / 3.0)
        size_min = min(bid_size, ask_size) if bid_size is not None and ask_size is not None else None
        size_s = 0.5 if size_min is None else min(1.0, max(0.0, size_min / 20.0))
        quality = round(0.42 * spread_s + 0.28 * oi_s + 0.20 * vol_s + 0.10 * size_s, 4)
        if not passed:
            quality = round(min(quality, 0.20), 4)
        evaluated.append({
            "status": "liquid" if passed else "illiquid",
            "passed": passed,
            "score": quality,
            "spread_pct": spread_pct,
            "open_interest": int(oi) if oi is not None else None,
            "volume": int(vol) if vol is not None else None,
            "reasons": reasons,
        })

    evaluated.sort(key=lambda item: (bool(item["passed"]), item["score"], -(item["spread_pct"] or 999.0)), reverse=True)
    return evaluated[0]


def _liquidity_factor(row: dict) -> float:
    dv = _finite(row.get("dollar_volume"))
    rel_vol = _finite(row.get("relative_volume"))
    if dv is not None and dv > 0:
        # 5-minute bar dollar volume: $50k (~0.2), $500k (~0.5), $5M (~0.8), $50M+ (1.0)
        dv_score = max(0.0, min(1.0, (math.log10(max(1.0, dv)) - 4.0) / 3.7))
    else:
        dv_score = 0.5
    if rel_vol is not None and rel_vol > 0:
        rv_score = max(0.0, min(1.0, rel_vol / 2.5))
    else:
        rv_score = 0.5
    return round(0.65 * dv_score + 0.35 * rv_score, 4)


def _spread_factor(row: dict) -> tuple[float, bool]:
    spread = _finite(row.get("spread_pct"))
    if spread is None:
        return 0.5, False
    if spread <= 0.05:
        return 1.0, False
    if spread <= 0.15:
        return 0.85, False
    if spread <= 0.35:
        return 0.65, False
    if spread <= 0.75:
        return 0.35, False
    return max(0.0, round(0.25 * (1.0 - min(1.0, (spread - 0.75) / 1.25)), 4)), spread > 0.75


def _volatility_factor(row: dict) -> float:
    atr = _finite(row.get("atr_pct"))
    if atr is None:
        return 0.5
    # Tradeable sweet spot: 0.25%..2.5% (5m) or up to ~4% daily without chaotic extremes.
    if 0.25 <= atr <= 2.5:
        return 1.0
    if 0.10 <= atr < 0.25:
        return round(0.4 + 0.6 * (atr - 0.10) / 0.15, 4)
    if 2.5 < atr <= 5.0:
        return round(max(0.35, 1.0 - 0.65 * (atr - 2.5) / 2.5), 4)
    return 0.2


def _relative_strength_factor(row: dict) -> float:
    rs = _finite(row.get("relative_strength_pct"))
    base_score = _finite(row.get("score")) or 0.0
    signals = row.get("signals") or {}
    breakout = row.get("breakout")
    rs_s = 0.5 if rs is None else max(0.0, min(1.0, 0.4 + min(3.0, abs(rs)) / 5.0))
    sig_s = min(1.0, (len(signals) * 0.35) + (0.35 if breakout else 0.0) + min(0.4, base_score / 15.0))
    return round(0.55 * rs_s + 0.45 * sig_s, 4)


def _catalyst_factor(row: dict) -> float:
    label = row.get("label")
    if not isinstance(label, dict):
        return 0.7
    catalyst = bool(label.get("catalyst"))
    regime = str(label.get("regime") or "unknown")
    attention = _finite(label.get("attention"))
    if catalyst or regime in ("event", "high_vol"):
        return 0.15
    base = 0.75 if regime in ("trend", "range") else 0.6
    if attention is not None:
        base = min(1.0, base + 0.25 * max(0.0, min(1.0, attention)))
    return round(base, 4)


def _comparison_reasons(winner: dict, loser: dict, *, options_mode: bool) -> list[str]:
    reasons = []
    if winner.get("in_position") and not loser.get("in_position"):
        reasons.append("active open position")
    w_focus = winner.get("focus") or "normal"
    l_focus = loser.get("focus") or "normal"
    if universe.FOCUS_RANK.get(w_focus, 1) < universe.FOCUS_RANK.get(l_focus, 1):
        reasons.append(f"higher owner focus ({w_focus} vs {l_focus})")
    if options_mode:
        w_opt = winner.get("option_liquidity") or {}
        l_opt = loser.get("option_liquidity") or {}
        if w_opt.get("passed") is True and l_opt.get("passed") is not True:
            reasons.append("liquid option contracts")
        elif (w_opt.get("score") or 0) > (l_opt.get("score") or 0) + 0.05:
            reasons.append("better option liquidity")
    w_sp, l_sp = _finite(winner.get("spread_pct")), _finite(loser.get("spread_pct"))
    if w_sp is not None and l_sp is not None and w_sp + 0.005 < l_sp:
        reasons.append(f"tighter spread ({w_sp:.2f}% vs {l_sp:.2f}%)")
    w_dv, l_dv = _finite(winner.get("dollar_volume")), _finite(loser.get("dollar_volume"))
    if w_dv is not None and l_dv is not None and w_dv > l_dv * 1.15:
        reasons.append("deeper dollar volume")
    w_rs, l_rs = _finite(winner.get("relative_strength_pct")), _finite(loser.get("relative_strength_pct"))
    if w_rs is not None and l_rs is not None and abs(w_rs) > abs(l_rs) + 0.25:
        reasons.append("stronger relative strength")
    if not reasons:
        reasons.append(
            f"higher composite suitability ({winner['composite_score']:.1f} vs {loser['composite_score']:.1f})"
        )
    return reasons


def _selection_summary(item: dict, *, options_mode: bool) -> str:
    parts = []
    factors = item["factors"]
    if item.get("in_position"):
        parts.append("active open position (top priority)")
    focus = item.get("focus")
    if focus == "high":
        parts.append("high-priority focus")
    elif focus == "low":
        parts.append("reduced focus")
    if factors["liquidity"] >= 0.7:
        parts.append("strong liquidity")
    sp = _finite(item.get("spread_pct"))
    if sp is not None and sp <= 0.15:
        parts.append(f"tight spread ({sp:.2f}%)")
    rs = _finite(item.get("relative_strength_pct"))
    if rs is not None and abs(rs) >= 0.75:
        parts.append(f"relative strength {rs:+.2f} pp vs SPY")
    if item.get("breakout"):
        parts.append(f"{item['breakout']} breakout")
    elif item.get("signals"):
        parts.append(f"{len(item['signals'])} active signal(s)")
    if options_mode:
        opt = item.get("option_liquidity") or {}
        if opt.get("passed") is True:
            parts.append("verified liquid options")
        elif opt.get("status") == "unverified":
            parts.append("option liquidity unverified")
    if not parts:
        parts.append(f"composite score {item['composite_score']:.1f}")
    return "Selected: " + ", ".join(parts) + "."


def rank_instruments(
    candidates,
    *,
    held_symbols=(),
    active_symbols=(),
    options_mode: bool = False,
    option_snapshots: dict | None = None,
    return_series: dict | None = None,
    correlation_threshold: float = CORRELATION_OVERLAP_THRESHOLD,
    focus_map: dict[str, str] | None = None,
    prioritize_held: bool = False,
    now=None,
) -> list[dict]:
    """Rank candidate instruments with multi-factor scores and overlapping exposure deduplication.

    Returns a new list of annotated dicts ordered by (not excluded, composite_score desc, score desc, symbol).
    When ``focus_map`` is supplied, applies bounded focus modifiers (never overriding hard disqualifiers).
    When ``prioritize_held`` is True, open positions sort strictly first among non-excluded instruments.
    Excluded items remain in the returned list with ``excluded=True`` and plain-language ``excluded_reason``
    so callers and UI can explain both selections and exclusions transparently.
    """
    held = {str(s).upper() for s in (held_symbols or ()) if s}
    active = {str(s).upper() for s in (active_symbols or ()) if s}
    existing = held | active
    snapshots = {str(k).upper(): v for k, v in (option_snapshots or {}).items()}
    returns = {str(k).upper(): v for k, v in (return_series or {}).items()}
    normalized_focus = {
        str(k).upper(): universe.normalize_focus(v)
        for k, v in (focus_map or {}).items()
    } if focus_map else {}

    items = []
    seen = set()
    for raw in candidates or ():
        if not isinstance(raw, dict) or not raw.get("symbol"):
            continue
        symbol = str(raw["symbol"]).upper()
        if symbol in seen:
            continue
        seen.add(symbol)
        row = dict(raw)
        row["symbol"] = symbol

        group_key, group_label = overlap_group(symbol)
        liq_f = _liquidity_factor(row)
        spread_f, wide_spread = _spread_factor(row)
        vol_f = _volatility_factor(row)
        rs_f = _relative_strength_factor(row)
        cat_f = _catalyst_factor(row)

        overlap_existing = overlap_with_held(
            symbol, existing, return_series=returns, correlation_threshold=correlation_threshold,
        )
        already_held = symbol in held
        already_active = symbol in active
        exposure_f = 0.0 if overlap_existing else (0.35 if (already_held or already_active) else 1.0)

        opt_info = None
        if options_mode:
            snap = row.get("option_snapshot")
            if snap is None:
                snap = snapshots.get(symbol)
            opt_info = assess_option_liquidity(snap, now=now)
            composite = (
                0.16 * liq_f
                + 0.14 * spread_f
                + 0.10 * vol_f
                + 0.14 * rs_f
                + 0.10 * cat_f
                + 0.14 * exposure_f
                + 0.22 * opt_info["score"]
            )
        else:
            composite = (
                0.22 * liq_f
                + 0.18 * spread_f
                + 0.12 * vol_f
                + 0.18 * rs_f
                + 0.12 * cat_f
                + 0.18 * exposure_f
            )

        factors = {
            "liquidity": liq_f,
            "spread": spread_f,
            "volatility": vol_f,
            "relative_strength": rs_f,
            "catalyst": cat_f,
            "exposure": exposure_f,
        }
        if options_mode:
            factors["option_liquidity"] = opt_info["score"]

        focus_level = normalized_focus.get(symbol) if normalized_focus else None
        focus_delta = universe.FOCUS_SCORE_DELTA[focus_level] if focus_level else 0.0
        if focus_level:
            factors["focus_delta"] = focus_delta
        composite_pts = round(max(0.0, min(100.0, composite * 100.0 + focus_delta)), 1)

        row.update(
            composite_score=composite_pts,
            factors=factors,
            focus=focus_level or "normal",
            in_position=already_held,
            overlap_group=group_key,
            overlap_label=group_label,
            overlaps_with=None,
            overlap_correlation=None,
            already_exposed=already_held or already_active,
            excluded=False,
            excluded_reason=None,
            selection_reason=None,
        )
        if options_mode:
            row["option_liquidity"] = opt_info

        if options_mode and opt_info and opt_info["passed"] is False:
            row["excluded"] = True
            row["excluded_reason"] = (
                "Excluded for options: contract liquidity gate failed ("
                + "; ".join(opt_info["reasons"]) + ")."
            )
        elif wide_spread:
            row["excluded"] = True
            row["excluded_reason"] = (
                f"Excluded: execution spread too wide ({float(row['spread_pct']):.2f}% > 0.75%)."
            )
        elif overlap_existing:
            row["excluded"] = True
            row["overlaps_with"] = overlap_existing["held_symbol"]
            row["overlap_group"] = overlap_existing["group"]
            row["overlap_label"] = overlap_existing["label"]
            row["overlap_correlation"] = overlap_existing["correlation"]
            row["excluded_reason"] = (
                f"Excluded: overlaps existing {overlap_existing['held_symbol']} exposure "
                f"({overlap_existing['label']}); avoiding redundant exposure."
            )

        items.append(row)

    # Cluster remaining non-excluded candidates that overlap (canonical cluster OR dynamic correlation >= threshold).
    eligible = [item for item in items if not item["excluded"]]
    adj: dict[str, set[str]] = defaultdict(set)
    edge_meta: dict[tuple[str, str], tuple[str, str, float | None]] = {}

    by_group: dict[str, list[dict]] = defaultdict(list)
    for item in eligible:
        if item["overlap_group"]:
            by_group[item["overlap_group"]].append(item)
    for gkey, members in by_group.items():
        if len(members) > 1:
            glabel = members[0]["overlap_label"] or gkey
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = members[i]["symbol"], members[j]["symbol"]
                    adj[a].add(b)
                    adj[b].add(a)
                    edge_meta[(min(a, b), max(a, b))] = (gkey, glabel, None)

    for i in range(len(eligible)):
        a = eligible[i]["symbol"]
        if a not in returns:
            continue
        for j in range(i + 1, len(eligible)):
            b = eligible[j]["symbol"]
            if b not in returns or b in adj[a]:
                continue
            corr = return_correlation(returns[a], returns[b])
            if corr is not None and corr >= correlation_threshold:
                adj[a].add(b)
                adj[b].add(a)
                edge_meta[(min(a, b), max(a, b))] = (
                    f"corr:{min(a, b)}_{max(a, b)}",
                    f"high return correlation (r={corr:.2f})",
                    corr,
                )

    def suitability_key(item: dict):
        opt = item.get("option_liquidity") or {}
        opt_pass = 2 if opt.get("passed") is True else (1 if opt.get("passed") is None else 0)
        sp = _finite(item.get("spread_pct"))
        dv = _finite(item.get("dollar_volume")) or 0.0
        # Prefer already-held vehicle inside a cluster so existing positions keep priority over switching.
        return (
            1 if item["already_exposed"] else 0,
            opt_pass if options_mode else 1,
            item["composite_score"],
            -(sp if sp is not None else 999.0),
            dv,
            item.get("score") or 0,
            item["symbol"],
        )

    by_symbol = {item["symbol"]: item for item in eligible}
    visited = set()
    for item in eligible:
        sym = item["symbol"]
        if sym in visited or sym not in adj:
            continue
        # Connected component of overlapping candidates.
        stack = [sym]
        component = []
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            component.append(by_symbol[cur])
            stack.extend(n for n in adj[cur] if n not in visited)
        if len(component) <= 1:
            continue
        component.sort(key=suitability_key, reverse=True)
        winner = component[0]
        defeated = []
        for loser in component[1:]:
            pair_key = (min(winner["symbol"], loser["symbol"]), max(winner["symbol"], loser["symbol"]))
            gkey, glabel, corr = edge_meta.get(pair_key, (
                winner["overlap_group"] or loser["overlap_group"] or "overlap",
                winner["overlap_label"] or loser["overlap_label"] or "correlated exposure",
                None,
            ))
            reasons = _comparison_reasons(winner, loser, options_mode=options_mode)
            loser["excluded"] = True
            loser["overlaps_with"] = winner["symbol"]
            loser["overlap_group"] = gkey
            loser["overlap_label"] = glabel
            loser["overlap_correlation"] = corr
            loser["excluded_reason"] = (
                f"Excluded: overlaps {winner['symbol']} ({glabel}); "
                f"{winner['symbol']} preferred for {', '.join(reasons)}."
            )
            defeated.append(f"{loser['symbol']} ({', '.join(reasons)})")
        if defeated:
            winner["selection_reason"] = (
                f"Selected over {'; '.join(defeated)}."
            )

    for item in items:
        if not item["excluded"] and not item["selection_reason"]:
            item["selection_reason"] = _selection_summary(item, options_mode=options_mode)

    items.sort(key=lambda item: (
        item["excluded"],
        0 if (prioritize_held and item.get("in_position")) else 1,
        -item["composite_score"],
        -(item.get("score") or 0),
        -((item.get("label") or {}).get("attention") or 0),
        item["symbol"],
    ))
    return items
