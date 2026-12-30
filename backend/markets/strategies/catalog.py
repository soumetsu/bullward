"""Pure-Python deterministic Tier-1 strategies for all 5 new asset classes (Prompt 100).

Zero LLM calls, zero I/O, zero network inside strategy evaluation. Every strategy takes strictly
causal bars/quotes/macro state and returns a structured proposal (direction, side, stop, target,
trail, risk-sized quantity, reason_code, explanation).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import math
from typing import Any

from ...indicators import ema, rsi
from ..calendars import market_status
from ..feeds.futures import FUTURES_BY_SYMBOL, front_month_info
from ..feeds.forex import FOREX_BY_SYMBOL, fx_notional_usd, pip_value_usd

STRATEGIES_BY_ASSET: dict[str, list[dict[str, Any]]] = {
    "crypto": [
        {
            "id": "crypto_trend_vol",
            "label": "24/7 Volatility-Targeted Trend",
            "default": True,
            "summary": "Uses BTC regime + EMA(12/26) trend alignment with ATR-scaled fractional sizing, staged winner trims, and wide-spread weekend protection.",
        },
        {
            "id": "crypto_breakout_mr",
            "label": "Crypto Breakout & Mean Reversion",
            "default": False,
            "summary": "Enters 20-bar Donchian breakouts in trending markets or deep RSI(14)<32 oversold snapbacks above the slow trend.",
        },
    ],
    "events": [
        {
            "id": "events_fair_value_kelly",
            "label": "Fair-Value Edge & Quarter-Kelly",
            "default": True,
            "summary": "Compares market implied probability against fair value, sizes via capped quarter-Kelly (max 3% per event), enforces tight spreads and liquidity floors, and auto-settles on resolution.",
        },
        {
            "id": "events_catalyst_news",
            "label": "Odds Drift & Catalyst Momentum",
            "default": False,
            "summary": "Rides confirmed probability repricing out of liquid mid-range contracts (15¢–85¢) with optional profit-taking before resolution.",
        },
    ],
    "futures": [
        {
            "id": "futures_dual_trend",
            "label": "Dual-Direction CME Trend (Long & Short)",
            "default": True,
            "summary": "Trades both long and short trends on CME Micro/E-Mini contracts with multiplier-exact ATR sizing, <=50% margin utilization cap, maintenance-window blackout, and pre-rollover auto-flatten.",
        },
        {
            "id": "futures_orb_momentum",
            "label": "Globex / Cash-Open Range Breakout",
            "default": False,
            "summary": "Captures directional range breakouts with tick-aligned hard stops, staged trimming, and trailing runner protection.",
        },
    ],
    "forex": [
        {
            "id": "fx_trend_carry",
            "label": "24/5 FX Trend & Carry",
            "default": True,
            "summary": "Aligns EMA trend direction with central-bank carry differentials, sizes in micro-lots (1,000 units) by pip stop risk, and gates thin rollover spreads.",
        },
        {
            "id": "fx_session_range",
            "label": "Session Range Mean-Reversion",
            "default": False,
            "summary": "Fades stretched RSI/Bollinger moves back toward the session mean with strict pip-spread caps and ATR-pip stops.",
        },
    ],
    "fixed_income": [
        {
            "id": "yield_curve_regime",
            "label": "Yield-Curve Regime & Duration Rotation",
            "default": True,
            "summary": "Classifies US Treasury curve regime (2s10s, 10Y trend, TIPS inflation, HY credit spreads) and rotates target duration across SGOV, SHY, IEF, TLT, TIP, and LQD.",
        },
        {
            "id": "commodities_macro_trend",
            "label": "Spot Commodities Macro Trend",
            "default": False,
            "summary": "Volatility-targeted trend allocator across Gold, Silver, Crude Oil, Copper, NatGas, and Agriculture proxies with ATR stops and staged trims.",
        },
    ],
}

RISK_PCT_BY_LEVEL = {"conservative": 0.0075, "balanced": 0.015, "aggressive": 0.025}


@dataclass(frozen=True)
class StrategyProposal:
    action: str               # "hold" | "buy" | "sell" | "buy_yes" | "buy_no" | "close"
    reason_code: str
    reason_text: str
    quantity: float = 0.0
    stop_price: float | None = None
    target_price: float | None = None
    trail_dist: float | None = None
    fair_prob: float | None = None
    edge_pct: float | None = None
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def strategies_for(asset_class: str) -> list[dict[str, Any]]:
    return list(STRATEGIES_BY_ASSET.get(asset_class, ()))


def _atr(bars: list[dict[str, Any]], period: int = 14) -> float | None:
    if len(bars) < period + 1:
        return None
    trs = []
    for prev, cur in zip(bars[-(period + 1):-1], bars[-period:]):
        tr = max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"]))
        trs.append(tr)
    val = sum(trs) / len(trs)
    return val if math.isfinite(val) and val > 0 else None


def evaluate_crypto(
    strategy: str,
    symbol: str,
    bars: list[dict[str, Any]],
    quote: dict[str, Any] | None,
    *,
    equity: float,
    cash: float,
    risk_level: str = "balanced",
    has_position: bool = False,
    btc_bullish: bool = True,
    config: dict[str, Any] | None = None,
) -> StrategyProposal:
    cfg = config or {}
    if not quote or quote.get("indicative"):
        return StrategyProposal("hold", "no_live_quote", "Waiting for live crypto L1 quote.")
    if len(bars) < 30:
        return StrategyProposal("hold", "warmup", f"Warming up crypto bars ({len(bars)}/30).")
    closes = [float(b["close"]) for b in bars]
    atr = _atr(bars, 14)
    if not atr:
        return StrategyProposal("hold", "no_atr", "ATR unavailable.")
    e12 = list(ema(closes, 12))[-1]
    e26 = list(ema(closes, 26))[-1]
    r14 = list(rsi(closes, 14))[-1]
    price = float(quote.get("ask") or closes[-1])
    if price <= 0 or e12 is None or e26 is None or r14 is None:
        return StrategyProposal("hold", "warmup", "Indicators warming up.")

    # Exit signal if already long and trend breaks cleanly.
    if has_position:
        if e12 < e26 and closes[-1] < e26:
            return StrategyProposal("close", "trend_break", f"EMA(12) crossed below EMA(26) on {symbol}.")
        return StrategyProposal("hold", "holding_position", "Position open; stops/trims managing risk.")

    if not btc_bullish and cfg.get("require_btc_regime", True) and symbol != "BTC-USD":
        return StrategyProposal("hold", "btc_regime_off", "BTC macro regime bearish; skipping altcoin entry.")

    stop_mult = float(cfg.get("stop_atr", 2.2))
    stop_dist = atr * stop_mult
    risk_pct = float(cfg.get("risk_pct", RISK_PCT_BY_LEVEL.get(risk_level, 0.015)))
    max_pos_pct = float(cfg.get("max_position_pct", 0.25))

    triggered = False
    reason = ""
    if strategy == "crypto_breakout_mr":
        hi20 = max(float(b["high"]) for b in bars[-21:-1])
        if closes[-1] > hi20 and e12 > e26:
            triggered = True
            reason = f"20-bar Donchian breakout above {hi20:.2f} with bullish EMA trend."
        elif r14 < 32.0 and closes[-1] > closes[-2] and closes[-1] > e26 * 0.96:
            triggered = True
            reason = f"Oversold RSI(14)={r14:.1f} snapback near trend support."
    else:
        if e12 > e26 and closes[-1] > e12 and 45.0 <= r14 <= 72.0:
            triggered = True
            reason = f"24/7 trend aligned (EMA12 {e12:.2f} > EMA26 {e26:.2f}, RSI {r14:.1f})."

    if not triggered:
        return StrategyProposal("hold", "no_setup", f"No {strategy} entry setup on {symbol}.")

    risk_dollars = equity * risk_pct
    qty = min(risk_dollars / max(stop_dist, 1e-6), (equity * max_pos_pct) / price, (cash * 0.98) / price)
    if qty * price < 10.0:
        return StrategyProposal("hold", "insufficient_cash", "Sized crypto order is under $10 minimum.")
    return StrategyProposal(
        action="buy", reason_code="signal_entry", reason_text=reason,
        quantity=round(qty, 6), stop_price=round(max(0.0001, price - stop_dist), 6),
        trail_dist=round(atr * 2.0, 6),
        meta={"atr": round(atr, 6), "rsi": round(r14, 2)},
    )


def evaluate_events(
    strategy: str,
    symbol: str,
    quote: dict[str, Any] | None,
    event_meta: dict[str, Any] | None,
    *,
    equity: float,
    cash: float,
    risk_level: str = "balanced",
    has_position: bool = False,
    ai_fair_prob: float | None = None,
    ai_rule_ambiguous: bool = False,
    bars: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
) -> StrategyProposal:
    cfg = config or {}
    if has_position:
        return StrategyProposal("hold", "holding_contract", "Event position held; awaiting target, stop, or settlement.")
    if not quote:
        return StrategyProposal("hold", "no_quote", "No event market quote available.")
    if ai_rule_ambiguous:
        return StrategyProposal("hold", "ambiguous_rules", "AI triage flagged ambiguous resolution criteria; watch-only.")

    yes_bid = float(quote.get("bid") or 0.0)
    yes_ask = float(quote.get("ask") or 0.0)
    if yes_bid <= 0 or yes_ask <= 0 or yes_ask < yes_bid:
        return StrategyProposal("hold", "invalid_book", "Event orderbook missing valid YES bid/ask.")
    spread = yes_ask - yes_bid
    max_spread = float(cfg.get("max_spread", 0.05))
    if spread > max_spread:
        return StrategyProposal("hold", "wide_spread", f"Spread {spread * 100:.1f}¢ exceeds {max_spread * 100:.1f}¢ cap.")

    mid = (yes_bid + yes_ask) / 2.0
    if not (0.08 <= mid <= 0.92):
        return StrategyProposal("hold", "tail_filter", f"Implied prob {mid * 100:.1f}% outside 8%–92% liquidity band.")

    liq = float((event_meta or {}).get("liquidity") or (quote.get("extra") or {}).get("liquidity") or 0.0)
    min_liq = float(cfg.get("min_liquidity", 250.0))
    if liq > 0 and liq < min_liq:
        return StrategyProposal("hold", "low_liquidity", f"Market liquidity ${liq:.0f} below ${min_liq:.0f} floor.")

    # Compute fair-value probability: combine AI estimate (if provided) + causal odds drift/reversion.
    fair_prob = ai_fair_prob
    if fair_prob is None and bars and len(bars) >= 6:
        recent = [float(b["close"]) for b in bars[-6:]]
        drift = recent[-1] - recent[0]
        if strategy == "events_catalyst_news" and abs(drift) >= 0.04:
            fair_prob = max(0.05, min(0.95, mid + drift * 0.5))
        elif strategy == "events_fair_value_kelly":
            avg = sum(recent) / len(recent)
            fair_prob = max(0.05, min(0.95, 0.65 * mid + 0.35 * avg))
    if fair_prob is None:
        return StrategyProposal("hold", "no_edge_estimate", "No fair-value probability edge detected.")

    min_edge = float(cfg.get("min_edge", 0.04))
    yes_edge = fair_prob - yes_ask
    no_ask = round(1.0 - yes_bid, 4)
    no_fair = 1.0 - fair_prob
    no_edge = no_fair - no_ask

    if yes_edge >= min_edge and yes_edge >= no_edge:
        side, ask_px, p_win, edge = "buy_yes", yes_ask, fair_prob, yes_edge
    elif no_edge >= min_edge:
        side, ask_px, p_win, edge = "buy_no", no_ask, no_fair, no_edge
    else:
        return StrategyProposal("hold", "edge_below_threshold",
                                f"Fair {fair_prob * 100:.1f}% vs market {mid * 100:.1f}% (< {min_edge * 100:.1f}% min edge).",
                                fair_prob=round(fair_prob, 4), edge_pct=round(max(yes_edge, no_edge) * 100, 2))

    # Fractional Kelly (quarter-Kelly default, capped strictly at max_event_pct of equity).
    kelly_mult = float(cfg.get("kelly_fraction", 0.25))
    full_kelly = edge / max(0.02, 1.0 - ask_px)
    max_event_pct = float(cfg.get("max_event_pct", 0.02 if risk_level == "conservative" else (0.03 if risk_level == "balanced" else 0.05)))
    stake = min(equity * max_event_pct, equity * max(0.0, full_kelly * kelly_mult), cash * 0.95)
    qty = int(math.floor(stake / max(0.01, ask_px)))
    if qty <= 0:
        return StrategyProposal("hold", "size_zero", "Kelly stake smaller than 1 contract.")

    tp = round(min(0.97, ask_px + edge * 0.8), 2) if cfg.get("take_profit_before_expiry", True) else None
    return StrategyProposal(
        action=side, reason_code="kelly_edge_entry",
        reason_text=f"{side.upper()} @ {ask_px * 100:.0f}¢ (fair {p_win * 100:.1f}%, edge +{edge * 100:.1f}%, ¼-Kelly).",
        quantity=float(qty), target_price=tp, fair_prob=round(fair_prob, 4), edge_pct=round(edge * 100, 2),
    )


def evaluate_futures(
    strategy: str,
    symbol: str,
    bars: list[dict[str, Any]],
    quote: dict[str, Any] | None,
    *,
    equity: float,
    free_margin: float,
    margin_utilization_pct: float,
    risk_level: str = "balanced",
    open_side: str | None = None,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
) -> StrategyProposal:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cfg = config or {}
    roll = front_month_info(symbol, now.date())
    if open_side and roll["days_to_rollover"] <= int(cfg.get("rollover_flatten_days", 3)):
        return StrategyProposal("close", "rollover_flatten", f"{symbol} ({roll['front_month']}) within {roll['days_to_rollover']}d of expiry; flattening.")
    status = market_status("futures", now)
    if not status["entry_allowed"]:
        return StrategyProposal("hold", "maintenance_blackout", f"CME futures entry paused ({status['session']}).")
    if not quote or quote.get("indicative") or quote.get("delayed"):
        return StrategyProposal("hold", "no_live_quote", "Live non-indicative Schwab futures quote required for entry.")
    if open_side is not None:
        return StrategyProposal("hold", "holding_position", f"Open {open_side} futures position managed by stops/trims.")
    max_util = float(cfg.get("max_margin_utilization_pct", 50.0))
    if margin_utilization_pct >= max_util:
        return StrategyProposal("hold", "margin_cap", f"Margin utilization {margin_utilization_pct:.1f}% >= {max_util:.0f}% cap.")
    if len(bars) < 30:
        return StrategyProposal("hold", "warmup", f"Warming up futures bars ({len(bars)}/30).")

    spec = FUTURES_BY_SYMBOL.get(symbol.upper())
    if not spec:
        return StrategyProposal("hold", "unknown_contract", f"Unsupported futures root {symbol}.")
    mult = float(spec["multiplier"])
    tick = float(spec["tick_size"])
    init_margin = float(spec["initial_margin"])
    closes = [float(b["close"]) for b in bars]
    atr = _atr(bars, 14)
    e12 = list(ema(closes, 12))[-1]
    e26 = list(ema(closes, 26))[-1]
    if not atr or e12 is None or e26 is None:
        return StrategyProposal("hold", "warmup", "Futures indicators warming up.")

    direction = 0
    reason = ""
    hi20 = max(float(b["high"]) for b in bars[-21:-1])
    lo20 = min(float(b["low"]) for b in bars[-21:-1])
    if strategy == "futures_orb_momentum":
        if closes[-1] > hi20 and closes[-1] > e12:
            direction, reason = 1, f"Breakout above 20-bar high ({hi20:.2f})."
        elif closes[-1] < lo20 and closes[-1] < e12:
            direction, reason = -1, f"Breakdown below 20-bar low ({lo20:.2f})."
    else:
        if e12 > e26 and closes[-1] > e12:
            direction, reason = 1, f"Bullish futures trend (EMA12 {e12:.2f} > EMA26 {e26:.2f})."
        elif e12 < e26 and closes[-1] < e12:
            direction, reason = -1, f"Bearish futures trend (EMA12 {e12:.2f} < EMA26 {e26:.2f})."
    if direction == 0:
        return StrategyProposal("hold", "no_setup", "No directional futures setup.")

    price = float(quote.get("ask") if direction > 0 else quote.get("bid") or closes[-1])
    stop_pts = max(tick * 4, round((atr * float(cfg.get("stop_atr", 2.0))) / tick) * tick)
    risk_dollars = equity * float(cfg.get("risk_pct", RISK_PCT_BY_LEVEL.get(risk_level, 0.015)))
    dollar_risk_per_contract = (stop_pts + tick * 2) * mult
    qty_by_risk = int(math.floor(risk_dollars / max(1.0, dollar_risk_per_contract)))
    # Enforce POST-FILL margin utilization cap (not just pre-fill).
    max_util_dollars = max(0.0, equity * (max_util / 100.0) - max(0.0, equity - free_margin))
    qty_by_margin = int(math.floor(min(free_margin * 0.60, max_util_dollars) / max(1.0, init_margin)))
    qty = min(qty_by_risk, qty_by_margin, int(cfg.get("max_contracts", 4)))
    if qty <= 0:
        return StrategyProposal("hold", "margin_or_risk_too_small",
                                f"Stop risk (${dollar_risk_per_contract:.0f}/ct) or margin (${init_margin:.0f}/ct) exceeds budget.")
    stop_px = round((price - direction * stop_pts) / tick) * tick
    return StrategyProposal(
        action="buy" if direction > 0 else "sell",
        reason_code="futures_trend_entry", reason_text=reason, quantity=float(qty),
        stop_price=round(stop_px, 6), trail_dist=round(atr * 1.8, 6),
        meta={"front_month": roll["front_month"], "multiplier": mult, "dollar_risk_per_ct": round(dollar_risk_per_contract, 2)},
    )


def evaluate_forex(
    strategy: str,
    symbol: str,
    bars: list[dict[str, Any]],
    quote: dict[str, Any] | None,
    *,
    equity: float,
    free_margin: float,
    risk_level: str = "balanced",
    open_side: str | None = None,
    carry_diff: float | None = None,
    now: datetime | None = None,
    config: dict[str, Any] | None = None,
    quote_lookup=None,
) -> StrategyProposal:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cfg = config or {}
    status = market_status("forex", now)
    if not status["entry_allowed"]:
        return StrategyProposal("hold", "session_closed", f"FX entry paused ({status['session']}).")
    if not quote or quote.get("indicative") or quote.get("delayed"):
        return StrategyProposal("hold", "no_live_quote", "Live FX L1 bid/ask (OANDA or Schwab) required for entries.")
    if open_side is not None:
        return StrategyProposal("hold", "holding_position", f"Open {open_side} FX position managed by stops/trims.")
    spec = FOREX_BY_SYMBOL.get(symbol.upper())
    if not spec:
        return StrategyProposal("hold", "unknown_pair", f"Unsupported FX pair {symbol}.")
    pip = float(spec["pip"])
    bid, ask = float(quote.get("bid") or 0), float(quote.get("ask") or 0)
    if bid <= 0 or ask <= 0 or ask < bid:
        return StrategyProposal("hold", "invalid_quote", "Invalid FX bid/ask.")
    spread_pips = (ask - bid) / pip
    max_pips = float(cfg.get("max_spread_pips", 3.0))
    if spread_pips > max_pips:
        return StrategyProposal("hold", "wide_spread", f"FX spread {spread_pips:.1f} pips exceeds {max_pips:.1f} pip cap.")
    if len(bars) < 30:
        return StrategyProposal("hold", "warmup", f"Warming up FX bars ({len(bars)}/30).")

    closes = [float(b["close"]) for b in bars]
    atr = _atr(bars, 14)
    e12 = list(ema(closes, 12))[-1]
    e26 = list(ema(closes, 26))[-1]
    r14 = list(rsi(closes, 14))[-1]
    if not atr or e12 is None or e26 is None or r14 is None:
        return StrategyProposal("hold", "warmup", "FX indicators warming up.")

    direction = 0
    reason = ""
    if strategy == "fx_session_range":
        if r14 < 30.0 and closes[-1] > closes[-2]:
            direction, reason = 1, f"FX oversold RSI(14)={r14:.1f} mean-reversion bounce."
        elif r14 > 70.0 and closes[-1] < closes[-2]:
            direction, reason = -1, f"FX overbought RSI(14)={r14:.1f} mean-reversion fade."
    else:
        if e12 > e26 and closes[-1] > e12 and (carry_diff is None or carry_diff >= -1.5):
            direction, reason = 1, f"FX uptrend (EMA12 > EMA26; carry {carry_diff:+.2f}%)." if carry_diff is not None else "FX uptrend (EMA12 > EMA26)."
        elif e12 < e26 and closes[-1] < e12 and (carry_diff is None or carry_diff <= 1.5):
            direction, reason = -1, f"FX downtrend (EMA12 < EMA26; carry {carry_diff:+.2f}%)." if carry_diff is not None else "FX downtrend (EMA12 < EMA26)."
    if direction == 0:
        return StrategyProposal("hold", "no_setup", "No FX entry setup.")

    price = ask if direction > 0 else bid
    stop_dist = max(pip * 12, atr * float(cfg.get("stop_atr", 1.8)))
    stop_pips = stop_dist / pip
    pip_val_micro = pip_value_usd(symbol, price, 1000.0, quote_lookup=quote_lookup)
    if pip_val_micro is None or pip_val_micro <= 0:
        return StrategyProposal("hold", "missing_usd_conversion", f"Fresh USD conversion quote required for {symbol}.")
    try:
        usd_per_micro = float(fx_notional_usd(symbol, 1000, price, quote_lookup=quote_lookup))
    except ValueError as exc:
        return StrategyProposal("hold", "missing_usd_conversion", str(exc))
    risk_dollars = equity * float(cfg.get("risk_pct", RISK_PCT_BY_LEVEL.get(risk_level, 0.015)))
    micro_lots = int(math.floor(risk_dollars / max(0.01, (stop_pips + spread_pips) * pip_val_micro)))
    max_micro = int(math.floor((free_margin * 10.0) / max(1.0, usd_per_micro)))  # conservative <=10x USD leverage
    units = min(micro_lots, max_micro, int(cfg.get("max_micro_lots", 50))) * 1000
    if units < 1000:
        return StrategyProposal("hold", "size_zero", "FX stop risk exceeds minimum 1 micro-lot (1,000 units).")
    stop_px = round(price - direction * stop_dist, 5 if pip == 0.0001 else 3)
    return StrategyProposal(
        action="buy" if direction > 0 else "sell",
        reason_code="fx_signal_entry", reason_text=reason, quantity=float(units),
        stop_price=stop_px, trail_dist=round(atr * 1.6, 5 if pip == 0.0001 else 3),
        meta={"stop_pips": round(stop_pips, 1), "spread_pips": round(spread_pips, 2), "micro_lots": units // 1000},
    )


def evaluate_fixed_income(
    strategy: str,
    symbol: str,
    bars: list[dict[str, Any]],
    quote: dict[str, Any] | None,
    *,
    equity: float,
    cash: float,
    risk_level: str = "balanced",
    has_position: bool = False,
    yield_curve: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> StrategyProposal:
    cfg = config or {}
    if not quote or quote.get("indicative"):
        return StrategyProposal("hold", "no_live_quote", "Live ETF quote required for Fixed Income/Commodities.")
    price = float(quote.get("ask") or quote.get("last") or 0.0)
    if price <= 0:
        return StrategyProposal("hold", "no_price", "Quote price unavailable.")

    if strategy == "yield_curve_regime":
        yc = yield_curve or {}
        spread_2s10s = yc.get("spread_2s10s")
        macro_map = {m["series"]: m["value"] for m in (yc.get("macro") or [])}
        hy_spread = macro_map.get("BAMLH0A0HYM2")
        breakeven = macro_map.get("T10YIE")
        # Deterministic target weights across duration ladder based on curve inversion & credit spreads.
        if spread_2s10s is not None and spread_2s10s < 0:
            regime = "inverted_defensive"
            targets = {"SGOV": 0.45, "SHY": 0.30, "TIP": 0.15, "GLD": 0.10}
        elif hy_spread is not None and hy_spread >= 4.5:
            regime = "credit_stress_flight_to_quality"
            targets = {"SGOV": 0.30, "IEF": 0.35, "TLT": 0.25, "GLD": 0.10}
        elif breakeven is not None and breakeven >= 2.5:
            regime = "inflation_tilt"
            targets = {"SGOV": 0.25, "TIP": 0.35, "GLD": 0.25, "CPER": 0.15}
        else:
            regime = "normal_steep_carry"
            targets = {"SHY": 0.20, "IEF": 0.35, "TLT": 0.20, "LQD": 0.15, "TIP": 0.10}

        target_w = targets.get(symbol.upper(), 0.0)
        if has_position and target_w == 0.0:
            return StrategyProposal("close", "regime_rotation_exit", f"Curve regime '{regime}' rotated out of {symbol}.")
        if not has_position and target_w > 0:
            dollars = min(equity * target_w, cash * 0.95)
            qty = round(dollars / price, 2)
            if qty * price < 25.0:
                return StrategyProposal("hold", "insufficient_cash", "Insufficient cash for target bond weight.")
            return StrategyProposal(
                action="buy", reason_code="yield_curve_allocation",
                reason_text=f"Yield-curve regime '{regime}' allocates {target_w * 100:.0f}% to {symbol}.",
                quantity=qty, meta={"regime": regime, "target_weight": target_w},
            )
        return StrategyProposal("hold", "on_target", f"{symbol} aligned with yield-curve regime '{regime}'.")

    # commodities_macro_trend
    if len(bars) < 25:
        return StrategyProposal("hold", "warmup", f"Warming up commodity bars ({len(bars)}/25).")
    closes = [float(b["close"]) for b in bars]
    atr = _atr(bars, 14)
    e10 = list(ema(closes, 10))[-1]
    e25 = list(ema(closes, 25))[-1]
    if not atr or e10 is None or e25 is None:
        return StrategyProposal("hold", "warmup", "Indicators warming up.")
    if has_position:
        if e10 < e25:
            return StrategyProposal("close", "trend_exit", f"Commodity trend reversed on {symbol}.")
        return StrategyProposal("hold", "holding_position", "Commodity trend active; stops managing risk.")
    if e10 > e25 and closes[-1] > e10:
        stop_dist = atr * float(cfg.get("stop_atr", 2.2))
        risk_dollars = equity * float(cfg.get("risk_pct", RISK_PCT_BY_LEVEL.get(risk_level, 0.015)))
        qty = round(min(risk_dollars / max(0.01, stop_dist), (equity * 0.25) / price, (cash * 0.95) / price), 2)
        if qty * price < 25.0:
            return StrategyProposal("hold", "insufficient_cash", "Sized commodity order below $25.")
        return StrategyProposal(
            action="buy", reason_code="commodity_trend_entry",
            reason_text=f"Macro commodity uptrend on {symbol} (EMA10 {e10:.2f} > EMA25 {e25:.2f}).",
            quantity=qty, stop_price=round(max(0.01, price - stop_dist), 2), trail_dist=round(atr * 2.0, 2),
        )
    return StrategyProposal("hold", "no_setup", f"No commodity trend entry on {symbol}.")
