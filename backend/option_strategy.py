"""One long option at a time per underlying. The analyst can decline any candidate."""
from dataclasses import replace
from datetime import datetime, timedelta, UTC
from decimal import Decimal
from uuid import uuid4
from . import venues, option_chain, risk
from .paper import transaction
from .workspace import workspace

RULES = ("Options mode replaces stock orders. Review the proposed contract, premium, quote delay and portfolio size. "
         "Only approve the supplied option_plan action or abstain using wait. On an up cross open a long call, "
         "on a down cross open a long put when flat. "
         "No writing. Reject unsupported or unaffordable orders. A buy option_plan carries a deterministic "
         "exit_plan (hard stop, take-profit, trailing stop, time cutoff) and risk-based quantity; do not alter them.")

# Long-premium exit defaults (fractions of premium). 0DTE uses tighter targets.
EXIT_DEFAULTS = {"stop_pct": 0.35, "take_profit_pct": 0.50, "trail_pct": 0.20}
ZERO_DTE_EXIT_DEFAULTS = {"stop_pct": 0.25, "take_profit_pct": 0.30, "trail_pct": 0.15}
EXPERIMENTAL_EXIT_DEFAULTS = {"stop_pct": .45, "take_profit_pct": .50, "trail_pct": None}
# Prompt 99: staged winning-position trimming on multi-contract paper option positions.
OPTION_SCALE_OUT_DEFAULTS = {
    "standard": ((0.30, 0.40), (0.65, 0.35)),
    "zero_dte": ((0.18, 0.45),),
}

# Target delta bands by horizon/style for deterministic Tier-1 contract scoring (Prompt 99).
DELTA_BANDS = {
    "scalp": (0.40, 0.55, 0.48),
    "intraday": (0.42, 0.58, 0.50),
    "swing": (0.58, 0.75, 0.65),
    "multi_sleeve": (0.55, 0.70, 0.62),
    "mean_reversion": (0.45, 0.62, 0.52),
    "high_iv": (0.62, 0.78, 0.70),  # deeper ITM reduces vega/IV-crush & theta burn when IVR >= 60
}


def local_iv_rank(db, symbol: str, current_iv: float | None = None) -> float | None:
    """Compute 0-100 IV Rank from locally stored ``option_iv`` history for ``symbol`` (read-only, Tier-1 safe)."""
    if db is None or not symbol:
        return None
    from contextlib import closing
    import sqlite3
    try:
        with closing(sqlite3.connect(str(db))) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='option_iv'").fetchone():
                return None
            rows = [float(r[0]) for r in conn.execute(
                "SELECT iv FROM option_iv WHERE code LIKE ? AND iv IS NOT NULL AND iv > 0 ORDER BY t DESC LIMIT 120",
                (f"{symbol.upper()}%",),
            ) if r[0] is not None]
    except Exception:
        return None
    if len(rows) < 5:
        return None
    cur = float(current_iv) if current_iv and current_iv > 0 else rows[0]
    lo, hi = min(rows), max(rows)
    if hi - lo < 1e-6:
        return 50.0
    return round(max(0.0, min(100.0, (cur - lo) / (hi - lo) * 100.0)), 2)


def score_contract(q: dict, spot: float, *, horizon: str | None = None, style: str | None = None,
                   iv_rank: float | None = None) -> float:
    """Deterministic Tier-1 quality score (higher is better) combining delta target fit, spread, OI/volume, and theta."""
    bid = risk._num(q.get("bid")) or 0.0
    ask = risk._num(q.get("ask")) or 0.0
    mid = (bid + ask) / 2.0 if bid > 0 and ask >= bid else (risk._num(q.get("last")) or 0.0)
    spread_pct = ((ask - bid) / mid) if mid > 0 and ask >= bid else 0.15
    spread_score = max(0.0, 1.0 - min(spread_pct / 0.10, 1.0))

    oi = max(0.0, float(risk._num(q.get("open_interest")) or 0.0))
    vol = max(0.0, float(risk._num(q.get("volume")) or 0.0))
    liq_score = min(1.0, (min(oi, 2000.0) / 2000.0) * 0.6 + (min(vol, 1000.0) / 1000.0) * 0.4)

    band_key = "high_iv" if (iv_rank is not None and iv_rank >= 60.0 and horizon != "scalp") else (
        style if style in DELTA_BANDS else (str(horizon or "intraday").lower() if str(horizon or "").lower() in DELTA_BANDS else "intraday")
    )
    lo_d, hi_d, target_d = DELTA_BANDS[band_key]
    raw_delta = risk._num(q.get("delta"))
    if raw_delta is not None and 0 < abs(raw_delta) <= 1:
        ad = abs(raw_delta)
        in_band = lo_d <= ad <= hi_d
        delta_score = (1.0 if in_band else 0.5) - min(0.5, abs(ad - target_d))
    else:
        # Fallback to moneyness distance when broker quote omits delta.
        dist_pct = abs(float(q.get("strike", spot)) - spot) / max(spot, 1.0)
        delta_score = max(0.0, 1.0 - dist_pct * 12.0)

    theta = abs(float(risk._num(q.get("theta")) or 0.0))
    theta_ratio = (theta / mid) if mid > 0 and theta > 0 else 0.02
    theta_score = max(0.0, 1.0 - min(theta_ratio / 0.08, 1.0))
    return round(0.42 * delta_score + 0.28 * spread_score + 0.18 * liq_score + 0.12 * theta_score, 6)


def build_vertical_spread(contracts, desired, spot, *, now, equity, risk_pct, buying_power=None,
                          max_contracts=None, max_position_pct=risk.DEFAULT_MAX_POSITION_PCT,
                          iv_rank: float | None = None, expiry_cutoff_mode=None, spot_time_ms=None,
                          allow_0dte=False, session_cutoff=None):
    """Defined-risk Bull Call / Bear Put vertical debit spread builder (Prompt 99).
    Enforces full expiry, 0DTE, pre-expiry, session-cutoff, and NBBO/spot-sync gates on BOTH legs."""
    session_dt = _as_dt(session_cutoff)
    cands = []
    for q in contracts:
        if q.get("kind") != desired:
            continue
        reasons = risk.expiry_gate(q["expiry"], now, risk.ZERO_DTE_ENTRY_CUTOFF)
        zero = risk.is_zero_dte(q["expiry"], now)
        if zero and not allow_0dte and not reasons:
            reasons = [risk.Reject("zero_dte_disabled", "0DTE entries are disabled for this run.")]
        eff_cutoff_mode = expiry_cutoff_mode or "day_before"
        if not zero and not reasons and eff_cutoff_mode == "day_before":
            cutoff_dt = risk.option_time_cutoff(q["expiry"], mode="day_before", now=now)
            if now.astimezone(UTC) + timedelta(minutes=5) >= cutoff_dt.astimezone(UTC):
                reasons = [risk.Reject("expiry_cutoff_passed", "Contract is past pre-expiry cutoff.")]
        if not reasons and session_dt is not None:
            if now.astimezone(UTC) + timedelta(minutes=5) >= session_dt.astimezone(UTC):
                reasons = [risk.Reject("session_cutoff_passed", "Contract is past session cutoff.")]
        if reasons:
            continue
        gate = risk.entry_gates(
            q, now=now, spot_time_ms=spot_time_ms if spot_time_ms is not None else q.get("quote_time_ms"),
            limits=risk.ZERO_DTE_LIMITS if zero else risk.OPTION_LIMITS,
        )
        if gate.ok:
            cands.append(q)
    if len(cands) < 2:
        return None
    long_leg = max(cands, key=lambda q: score_contract(q, spot, horizon="swing", iv_rank=iv_rank))
    same_exp = [q for q in cands if q["expiry"] == long_leg["expiry"] and q["symbol"] != long_leg["symbol"]]
    if desired == "CALL":
        short_cands = [q for q in same_exp if float(q["strike"]) > float(long_leg["strike"])]
    else:
        short_cands = [q for q in same_exp if float(q["strike"]) < float(long_leg["strike"])]
    if not short_cands:
        return None
    short_leg = min(short_cands, key=lambda q: abs(abs(risk._num(q.get("delta")) or 0.30) - 0.30))
    long_ask = risk._num(long_leg.get("ask")) or risk._num(long_leg.get("last")) or 0.0
    short_bid = risk._num(short_leg.get("bid")) or risk._num(short_leg.get("last")) or 0.0
    net_debit = round(long_ask - short_bid, 4)
    width = abs(float(short_leg["strike"]) - float(long_leg["strike"]))
    if net_debit <= 0.05 or width <= net_debit:
        return None
    max_profit = round(width - net_debit, 4)
    sized = risk.size_entry(equity, risk_pct, net_debit, price=net_debit, cash=buying_power, slippage=0.02,
                            multiplier=risk.OPTION_MULTIPLIER, max_position_pct=max_position_pct,
                            max_quantity=max_contracts)
    if sized["quantity"] <= 0:
        return None
    cutoff = earliest_option_cutoff(long_leg["expiry"], now=now, expiry_cutoff_mode=expiry_cutoff_mode or "day_before")
    plan = risk.build_exit_plan(net_debit, stop_pct=0.45, take_profit=round(net_debit + 0.65 * max_profit, 4),
                                trail_pct=0.18, time_cutoff=cutoff, expiry=long_leg["expiry"], now=now)
    plan = replace(plan, scale_out=((0.35, 0.50),))
    return {
        "structure": "bull_call_spread" if desired == "CALL" else "bear_put_spread",
        "long_leg": long_leg["symbol"], "short_leg": short_leg["symbol"],
        "expiry": long_leg["expiry"], "width": width, "net_debit": net_debit, "max_profit": max_profit,
        "quantity": sized["quantity"], "exit_plan": plan, "sizing": sized,
    }


def _extract_signal(facts: dict) -> str | None:
    """Support directional signals from ANY strategy (Active, Auto-Select, Legacy Intraday, or SMA crossover)."""
    raw = facts.get("signal")
    if isinstance(raw, (int, float)) and raw != 0:
        return "up" if raw > 0 else "down"
    if isinstance(raw, str) and raw.lower() in ("up", "down", "buy", "sell", "long", "short"):
        return "up" if raw.lower() in ("up", "buy", "long") else "down"
    hr = facts.get("high_risk_entry") or facts.get("strategy_signal") or {}
    if isinstance(hr, dict) and hr.get("signal"):
        return "up" if float(hr["signal"]) > 0 else "down"
    return (facts.get("sma") or {}).get("crossover")

# Horizon-aware DTE selection windows (calendar days to expiration).
HORIZON_DTE_TARGETS = {
    "scalp": {"min_dte": 0, "target_dte": 2, "max_dte": 7, "fallback_min_dte": 1},
    "intraday": {"min_dte": 2, "target_dte": 6, "max_dte": 21, "fallback_min_dte": 2},
    "swing": {"min_dte": 14, "target_dte": 30, "max_dte": 60, "fallback_min_dte": 7},
    "multi_sleeve": {"min_dte": 30, "target_dte": 45, "max_dte": 60, "fallback_min_dte": None},
}


def choose_expiry(dates, *, now, horizon=None, allow_0dte=False):
    """Select the listed expiration date best suited for ``horizon`` (or None to keep default chain)."""
    if not dates or not horizon or str(horizon).lower() not in HORIZON_DTE_TARGETS:
        return None
    spec = HORIZON_DTE_TARGETS[str(horizon).lower()]
    today = risk.to_eastern(now).date()
    min_dte = spec["min_dte"] if (allow_0dte or spec["min_dte"] > 0) else 1
    parsed = []
    for raw in dates:
        try:
            exp = risk._expiry_date(raw)
        except ValueError:
            continue
        dte = (exp - today).days
        if dte < 0:
            continue
        parsed.append((dte, exp.isoformat()))
    if not parsed:
        return None
    in_window = [item for item in parsed if min_dte <= item[0] <= spec["max_dte"]]
    if in_window:
        return min(in_window, key=lambda item: (abs(item[0] - spec["target_dte"]), item[0]))[1]
    if spec["fallback_min_dte"] is None:
        return None
    fallback = [item for item in parsed if item[0] >= spec["fallback_min_dte"]]
    if fallback:
        return min(fallback, key=lambda item: (abs(item[0] - spec["target_dte"]), item[0]))[1]
    return None


def account(db,book,symbol,refresh=False):
    p=next(p for p in workspace(db)["portfolios"] if p["id"]==book)
    if refresh and (datetime.now(UTC)-datetime.fromisoformat(p["synced"])).total_seconds()>45:
        venues.refresh(db,book)
        p=next(p for p in workspace(db)["portfolios"] if p["id"]==book)
    return dict(book=book,cash=p["cash"],value=p["value"],positions=p["position_details"],
                shares=next((int(x["shares"]) for x in p["positions"] if x["symbol"]==symbol),0),
                venue="Webull paper" if p.get("webull") else "Local simulation",
                option_power=p.get("option_power",p["cash"]),as_of=p.get("synced",venues.now()))


def _as_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def earliest_option_cutoff(expiry, *, now, session_cutoff=None, scalp_cutoff=None, expiry_cutoff_mode=None):
    """Earliest mandatory flatten datetime across expiry, pre-expiry, same-day session, and scalp cutoffs."""
    cutoffs = [risk.flatten_time(expiry)]
    zero = risk.is_zero_dte(expiry, now)
    if not zero and expiry_cutoff_mode in risk.OPTION_EXPIRY_CUTOFF_MODES:
        cutoffs.append(risk.option_time_cutoff(expiry, mode=expiry_cutoff_mode, now=now))
    for extra in (session_cutoff, scalp_cutoff):
        dt = _as_dt(extra)
        if dt is not None:
            cutoffs.append(dt)
    return risk.to_eastern(min(cutoffs, key=lambda dt: dt.astimezone(UTC)))


def select_contract(contracts, desired, spot, *, now, spot_time_ms=None, allow_0dte=False,
                    limits=risk.OPTION_LIMITS, zero_dte_limits=risk.ZERO_DTE_LIMITS,
                    entry_cutoff=risk.ZERO_DTE_ENTRY_CUTOFF, require_delta=False,
                    expiry_cutoff_mode=None, session_cutoff=None, multi_day_options_sleeve=False,
                    horizon=None, style=None, iv_rank=None):
    """Pure Tier 1 leg selection: highest-scoring contract of ``desired`` kind passing every gate.

    Scores delta-band fit, spread tightness, OI/volume liquidity, and theta efficiency (falling back
    cleanly to nearest-to-spot when Greeks are absent).
    Returns (quote or None, gate result dict for the chosen quote, {symbol: [reject codes]}).
    """
    rejected, passing = {}, []
    session_dt = _as_dt(session_cutoff)
    for q in contracts:
        if q.get("kind") != desired:
            continue
        if multi_day_options_sleeve:
            dte = (risk._expiry_date(q["expiry"]) - risk.to_eastern(now).date()).days
            delta = risk._num(q.get("delta"))
            if not 30 <= dte <= 60:
                rejected[q["symbol"]] = ["multi_day_dte"]
                continue
            if delta is None or not .55 <= abs(delta) <= .70 or (delta > 0) != (desired == "CALL"):
                rejected[q["symbol"]] = ["multi_day_delta"]
                continue
            expiry_cutoff_mode = "day_before"
        reasons = risk.expiry_gate(q["expiry"], now, entry_cutoff)
        zero = risk.is_zero_dte(q["expiry"], now)
        if zero and not allow_0dte and not reasons:
            reasons = [risk.Reject("zero_dte_disabled", "0DTE entries are disabled for this run.")]
        if not zero and not reasons and expiry_cutoff_mode == "day_before":
            cutoff_dt = risk.option_time_cutoff(q["expiry"], mode="day_before", now=now)
            if now.astimezone(UTC) + timedelta(minutes=5) >= cutoff_dt.astimezone(UTC):
                reasons = [risk.Reject(
                    "expiry_cutoff_passed",
                    "Contract is already within or past its 1-day-before-expiry safety flatten cutoff.",
                )]
        if not reasons and session_dt is not None:
            if now.astimezone(UTC) + timedelta(minutes=5) >= session_dt.astimezone(UTC):
                reasons = [risk.Reject(
                    "session_cutoff_passed",
                    "Contract is already within or past the same-day session flatten cutoff.",
                )]
        if reasons:
            rejected[q["symbol"]] = [r.code for r in reasons]
            continue
        if require_delta:
            delta = risk._num(q.get("delta"))
            if delta is None or not 0 < abs(delta) <= 1 or (delta > 0) != (desired == "CALL"):
                rejected[q["symbol"]] = ["option_delta_unavailable"]
                continue
        gate = risk.entry_gates(q, now=now, spot_time_ms=spot_time_ms, limits=zero_dte_limits if zero else limits)
        if gate.ok:
            passing.append((q, gate))
        else:
            rejected[q["symbol"]] = list(gate.codes)
    if not passing:
        return None, None, rejected
    if horizon or style or iv_rank is not None:
        q, gate = max(
            passing,
            key=lambda item: (
                score_contract(item[0], spot, horizon=horizon, style=style, iv_rank=iv_rank),
                -abs(item[0]["strike"] - spot),
            ),
        )
    else:
        q, gate = min(passing, key=lambda item: (abs(item[0]["strike"] - spot), item[0]["expiry"]))
    return q, gate.to_dict(), rejected


def size_and_plan(q, price, equity, *, risk_pct, now, buying_power=None, max_contracts=None, exits=None,
                  max_position_pct=risk.DEFAULT_MAX_POSITION_PCT, scalp=None, expiry_cutoff_mode=None,
                  session_cutoff=None, small_portfolio_override=False, multi_day_options_sleeve=False):
    """Risk-sized contract count and exit plan for a long option bought at ``price``.

    Contracts = floor((Equity * RiskPct) / ((StopDistance + Slippage) * 100)), capped by premium buying
    power, ``max_position_pct`` of equity in premium and ``max_contracts``. Scalp distances come from the
    profile and frozen premium ATR, while legacy plans size from their fixed percentage hard stop.
    Attaches the earliest mandatory flatten cutoff across expiry, pre-expiry (e.g., 15:30 ET one trading day
    prior to expiry), same-day session flatten (when overnight holding is disabled), and scalp session cutoffs.
    0DTE always flattens 15:30-15:45 ET.
    When ``small_portfolio_override`` is True on an account under ``$6,000`` equity and standard risk/notional
    caps yield 0 contracts, permits at most 1 contract provided buying power covers it and contract notional
    does not exceed 50% of equity (hard stops, liquidity, and expiry flatten remain unchanged).
    Returns quantity zero when the candidate cannot be traded within these limits.
    """
    zero = risk.is_zero_dte(q["expiry"], now)
    rules = dict(ZERO_DTE_EXIT_DEFAULTS if zero else EXIT_DEFAULTS, **(exits or {}))
    if multi_day_options_sleeve:
        dte = (risk._expiry_date(q["expiry"]) - risk.to_eastern(now).date()).days
        delta = risk._num(q.get("delta"))
        if not 30 <= dte <= 60 or delta is None or not .55 <= abs(delta) <= .70:
            return dict(quantity=0, sizing={"reason": "Experimental options require 30–60 DTE and 0.55–0.70 delta."})
        rules = EXPERIMENTAL_EXIT_DEFAULTS
        expiry_cutoff_mode = "day_before"
        small_portfolio_override = False
    bid, ask = risk._num(q.get("bid")), risk._num(q.get("ask"))
    slippage = max(0.01, round((ask - bid) / 2, 4)) if bid and ask and ask >= bid else 0.01
    effective_cutoff = earliest_option_cutoff(
        q["expiry"], now=now, session_cutoff=session_cutoff,
        scalp_cutoff=scalp.get("time_cutoff") if scalp else None,
        expiry_cutoff_mode=expiry_cutoff_mode,
    )
    if scalp:
        # A first-order premium move per share, using the Greek on the gated entry quote.
        atr = scalp["underlying_atr"] * abs(float(q["delta"]))
        profile = scalp["profile"]
        stop = atr * profile.stop_atr
        if stop >= float(price) or float(price) <= .01:
            return dict(quantity=0, sizing={"reason": "The scalp ATR stop leaves no executable premium stop."})
        plan = risk.build_exit_plan(
            price, stop_distance=stop, take_profit=float(price) + atr * profile.target_atr if profile.target_atr else None,
            trail_distance=atr * profile.trail_atr if profile.trail_atr else None,
            time_cutoff=effective_cutoff, expiry=q["expiry"], now=now)
        plan = replace(plan, premium_atr=atr, max_hold_seconds=scalp["max_hold_seconds"],
                       breakeven_after_r=profile.breakeven_after_r, flatten_on_event=profile.event_exit == "flatten")
        if bid is not None and bid <= plan.active_stop(float(price))[0]:
            return dict(quantity=0, sizing={"reason": "The current bid already touches the scalp option stop."})
    else:
        plan = risk.build_exit_plan(price, stop_pct=rules["stop_pct"], take_profit_pct=rules.get("take_profit_pct"),
                                    trail_pct=rules.get("trail_pct"), time_cutoff=effective_cutoff, expiry=q["expiry"],
                                    now=now)
        scale_out = rules.get("scale_out", OPTION_SCALE_OUT_DEFAULTS["zero_dte" if zero else "standard"])
        if scale_out and not multi_day_options_sleeve:
            plan = replace(plan, scale_out=tuple((float(r), float(f)) for r, f in scale_out))
    # A trail can already be active at the fill. Size against the same effective stop
    # that the monitor will use on the first quote.
    stop = round(float(price) - (plan.active_stop(float(price))[0] if scalp else plan.stop_loss), 10)
    budgeted_loss = float(price) if multi_day_options_sleeve else stop
    sized = risk.size_entry(equity, risk_pct, budgeted_loss, price=price, cash=buying_power, slippage=slippage,
                            multiplier=risk.OPTION_MULTIPLIER, max_position_pct=max_position_pct,
                            max_quantity=max_contracts)
    qty = sized["quantity"]
    override_used = False
    override_note = None
    eq_dec = risk._dec(equity)
    price_dec = risk._dec(price)
    bp_dec = risk._dec(buying_power) if buying_power is not None else None
    if (
        qty == 0
        and small_portfolio_override
        and eq_dec is not None
        and Decimal("0") < eq_dec < risk.SMALL_PORTFOLIO_OPTION_THRESHOLD
        and price_dec is not None
        and price_dec > 0
        and sized.get("limited_by") in ("risk", "notional")
        and (max_contracts is None or int(max_contracts) >= 1)
    ):
        contract_cost = (price_dec * Decimal(risk.OPTION_MULTIPLIER)).quantize(Decimal("0.01"))
        max_small_notional = (eq_dec * risk.SMALL_PORTFOLIO_OPTION_MAX_PCT).quantize(Decimal("0.01"))
        if bp_dec is not None and contract_cost > bp_dec:
            sized = dict(sized, limited_by="cash",
                         reason="Insufficient premium buying power for 1 contract under the small-portfolio override.")
        elif contract_cost > max_small_notional:
            sized = dict(sized, limited_by="notional",
                         reason=f"1 contract (${contract_cost}) exceeds the {risk.SMALL_PORTFOLIO_OPTION_MAX_PCT:.0%} "
                                "small-portfolio single-contract safety cap.")
        else:
            qty = 1
            override_used = True
            stop_dec = risk._dec(stop) or Decimal("0")
            slip_dec = risk._dec(slippage) or Decimal("0")
            risk_dollars = ((stop_dec + slip_dec) * Decimal(risk.OPTION_MULTIPLIER)).quantize(Decimal("0.01"))
            eff_risk_pct = round(float(risk_dollars / eq_dec) * 100.0, 2)
            eff_notional_pct = round(float(contract_cost / eq_dec) * 100.0, 2)
            override_note = (
                f"Small-portfolio (<${int(risk.SMALL_PORTFOLIO_OPTION_THRESHOLD):,}) override: allowing 1 contract "
                f"({eff_notional_pct:.1f}% of equity, ~{eff_risk_pct:.1f}% stop risk)."
            )
            sized = dict(
                sized, quantity=1, dollars_at_risk=str(risk_dollars), notional=str(contract_cost),
                limited_by="small_portfolio_override", small_portfolio_override=True,
                effective_risk_pct=eff_risk_pct, effective_notional_pct=eff_notional_pct,
                warning=override_note,
            )
            sized.pop("reason", None)
    sizing = dict(sized, equity=str(equity), stop_distance=stop, slippage=slippage,
                  max_loss=sized["dollars_at_risk"], instrument="option",
                  small_portfolio_override=override_used)
    if override_note:
        sizing["warning"] = override_note
    if effective_cutoff is not None and now.astimezone(UTC) >= effective_cutoff.astimezone(UTC):
        qty = 0
        sizing = dict(sizing, quantity=0, limited_by="time_cutoff",
                      reason="The option's mandatory flatten cutoff has already passed.")
    return dict(quantity=qty, risk_quantity=sized["risk_quantity"], exit_plan=plan, sizing=sizing)


def _spot_time(chain, symbol):
    if chain.get("spot_time"):
        return chain["spot_time"]
    try:
        from . import webull
        return webull.snapshot(symbol)["time"]
    except Exception:
        return None


def candidate(db,facts,now=None,*,scalp=None):
    now=now or datetime.now(UTC)
    signal=_extract_signal(facts)
    if signal not in ("up","down"):
        return {"reason":"No crossover."}
    symbol=facts["symbol"]
    desired="CALL" if signal=="up" else "PUT"
    account=facts["account"]
    held=[(option_chain.contract(p["symbol"]),int(p["shares"])) for p in account["positions"]
          if p.get("instrument")=="OPTION" and option_chain.contract(p["symbol"])["underlying"]==symbol]
    if held:
        return {"reason": "An option position already exists on this ticker."}
    allow_0dte=bool(facts.get("allow_0dte")) and risk.zero_dte_entry_allowed(now)
    horizon=facts.get("horizon")
    experimental = horizon == "multi_sleeve"
    if experimental and facts.get("multi_day_options_sleeve") is not True:
        return {"reason": "The experimental multi-day options sleeve is disabled."}
    if experimental:
        allow_0dte = False
    expiry_cutoff_mode=facts.get("option_expiry_cutoff")
    session_cutoff=facts.get("session_cutoff")
    chain=option_chain.chain(db,symbol,count=5)
    target_expiry=choose_expiry(chain.get("dates"), now=now, horizon=horizon, allow_0dte=allow_0dte)
    if target_expiry and target_expiry != chain.get("expiry"):
        targeted=option_chain.chain(db,symbol,expiry=target_expiry,count=5)
        contracts=list(targeted["contracts"])
        # For swing/intraday multi-day holds, prefer the targeted expiry; only mix default chain if targeted has none.
        if not contracts:
            contracts=list(chain["contracts"])
    else:
        contracts=list(chain["contracts"])
    if allow_0dte and horizon != "swing" and risk.to_eastern(now).date().isoformat() in chain.get("dates",[]):
        today=option_chain.chain(db,symbol,expiry=risk.to_eastern(now).date().isoformat(),count=5)
        contracts+=today["contracts"]
    iv_rank = local_iv_rank(db, symbol)
    style = (facts.get("strategy_style") or (facts.get("high_risk_entry") or {}).get("style"))
    q,gate,rejected=select_contract(contracts,desired,chain["spot"],now=now,
                                    spot_time_ms=_spot_time(chain,symbol),allow_0dte=allow_0dte,
                                    require_delta=bool(scalp), expiry_cutoff_mode=expiry_cutoff_mode,
                                    session_cutoff=session_cutoff, multi_day_options_sleeve=experimental,
                                    horizon=horizon, style=style, iv_rank=iv_rank)
    if not q:
        codes=sorted({c for v in rejected.values() for c in v})
        return {"reason":"No contract passed the liquidity and freshness gates"+(f": {', '.join(codes)}." if codes else "."),
                "rejected":rejected}
    side="BUY"
    price=option_chain.executable(q,side)
    level=facts.get("risk_level","balanced")
    risk_pct=float(facts.get("risk_pct") or risk.RISK_PCT.get(level,risk.RISK_PCT["balanced"]))
    power=min(Decimal(str(account["cash"])),Decimal(str(account["option_power"])))
    # Vertical spread execution requires atomic two-leg order storage & net-value monitoring; single-leg
    # paper option routing stays strictly single-leg (build_vertical_spread remains available for analysis/Lab).
    sized=size_and_plan(q,price,account["value"],risk_pct=risk_pct,now=now,buying_power=power,
                        max_contracts=facts.get("max_contracts"),exits=facts.get("option_exits"),
                        max_position_pct=facts.get("max_position_pct",risk.DEFAULT_MAX_POSITION_PCT),
                        scalp=scalp, expiry_cutoff_mode=expiry_cutoff_mode, session_cutoff=session_cutoff,
                        small_portfolio_override=bool(facts.get("small_portfolio_options_override")),
                        multi_day_options_sleeve=experimental)
    qty=sized["quantity"]
    if qty<=0:
        reason=sized["sizing"].get("reason") or "Risk budget is smaller than one contract's stop loss."
        if sized["sizing"].get("limited_by")=="cash":
            reason="Insufficient premium buying power."
        return {"reason":reason,"sizing":sized["sizing"]}
    extra=dict(exit_plan=sized["exit_plan"].to_dict(),sizing=sized["sizing"],gates=gate,
               zero_dte=sized["exit_plan"].zero_dte)
    if iv_rank is not None:
        extra["iv_rank"] = iv_rank
    if experimental:
        extra.update(experimental=True, risk_basis="full_premium")
    return dict(action="buy", quantity=qty, code=q["symbol"], limit=str(price), premium=str(price * 100 * qty),
                quote={k: v for k, v in q.items() if k != "history"}, **extra)


def exit_check(plan, bar, *, now=None, high_water=None, quantity: int | None = None, original_quantity: int | None = None):
    """Tier 1 wrapper for the engine: evaluate a stored option_plan['exit_plan'] (with staged trimming when quantity given)."""
    if quantity is not None:
        return risk.evaluate_exit_with_trim(
            plan, bar, quantity=int(quantity), original_quantity=original_quantity, now=now, high_water=high_water
        ).to_dict()
    return risk.evaluate_exit(plan, bar, now=now, high_water=high_water).to_dict()


def route(db,job,facts,action,qty):
    try:
        plan=facts.get("option_plan")
        if plan and (plan.get("short_code") or plan.get("structure") in ("bull_call_spread", "bear_put_spread")):
            raise ValueError("Multi-leg vertical spread routing requires atomic two-leg support; refusing single-leg fallback.")
        code=plan["code"] if plan else facts["symbol"]
        limit=Decimal(plan["limit"] if plan else str(facts["close"])).quantize(Decimal(".01"))
        status,reason=venues.submit(db,facts["account"]["book"],code,bool(plan),
                                    "BUY" if action=="buy" else "SELL",qty,limit,uuid4().hex,job)
    except Exception as exc:
        status,reason="skipped",str(exc) if isinstance(exc,ValueError) else "Paper routing failed. Check history before retrying."
    with transaction(db) as c:
        c.execute("UPDATE paper_automation_jobs SET status=?,reason=? WHERE id=? AND status='routing'",(status,reason,job))
