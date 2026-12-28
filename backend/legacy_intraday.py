"""High-risk Legacy intraday & scalp multi-strategy engine (PAPER + LEGACY ONLY).

Strictly isolated from Active (24h+ Multi-Sleeve), Auto-Horizon Swing, Guided Investing, and LIVE trading.
Zero LLM calls, zero I/O, zero network in Tier 1. Every strategy is strictly causal (completed regular-session
bars up to and including the decision candle only; rolling windows use strictly prior bars) and every trade
carries explicit hard ATR stops, Level 1 quote/spread gates, an aggregate open stop-risk cap, a session
daily-loss circuit breaker, and mandatory same-day flatten (15:55 ET stocks; 15:30 ET 0DTE options).
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time as dtime, timedelta
import math

from . import exits, risk
from .timeframes import EASTERN, INTERVAL_MINUTES, session_bounds

HIGH_RISK_INTRADAY_STRATEGY = "high-risk-intraday-v1"
SUPPORTED_INTERVALS = ("1m", "5m", "15m", "1h")
DEFAULT_INTERVAL = "15m"
HORIZON_BY_INTERVAL = {"1m": "scalp", "5m": "scalp", "15m": "intraday", "1h": "intraday"}

# Hard upper safety bounds even on max_risk paper runs (still strictly dollar-risk sized with hard stops).
MAX_RISK_PCT = 0.10
MAX_POSITION_PCT = 0.80
MAX_POSITIONS = 15
MAX_OPEN_STOP_RISK = 0.50
MAX_DAILY_LOSS_LIMIT = 0.30
MAX_CLUSTER_CAP = 8


@dataclass(frozen=True)
class IntradayRiskTier:
    id: str
    label: str
    summary: str
    risk_pct: float
    confluence_boost: float
    max_confluence_risk_pct: float
    max_position_pct: float
    max_positions: int
    max_open_stop_risk: float
    daily_loss_limit: float
    reentry_cooldown_minutes: int
    cluster_cap: int
    stop_scale: float = 1.0
    trail_scale: float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)


AGGRESSION_TIERS: dict[str, IntradayRiskTier] = {
    "high": IntradayRiskTier(
        id="high",
        label="High Risk",
        summary="3% risk/trade (3.75% on confluence), 35% max position, 8 open max, 18% stop-risk cap, 8% daily loss limit.",
        risk_pct=0.03,
        confluence_boost=1.25,
        max_confluence_risk_pct=0.04,
        max_position_pct=0.35,
        max_positions=8,
        max_open_stop_risk=0.18,
        daily_loss_limit=0.08,
        reentry_cooldown_minutes=2,
        cluster_cap=4,
        stop_scale=1.0,
        trail_scale=1.0,
    ),
    "very_high": IntradayRiskTier(
        id="very_high",
        label="Very High Risk",
        summary="5% risk/trade (6.5% on confluence), 50% max position, 12 open max, 30% stop-risk cap, 15% daily loss limit.",
        risk_pct=0.05,
        confluence_boost=1.30,
        max_confluence_risk_pct=0.065,
        max_position_pct=0.50,
        max_positions=12,
        max_open_stop_risk=0.30,
        daily_loss_limit=0.15,
        reentry_cooldown_minutes=1,
        cluster_cap=6,
        stop_scale=1.0,
        trail_scale=1.1,
    ),
    "max_risk": IntradayRiskTier(
        id="max_risk",
        label="Max Risk",
        summary="8% risk/trade (10% on confluence), 75% max position, 15 open max, 45% stop-risk cap, 25% daily loss limit.",
        risk_pct=0.08,
        confluence_boost=1.25,
        max_confluence_risk_pct=0.10,
        max_position_pct=0.75,
        max_positions=15,
        max_open_stop_risk=0.45,
        daily_loss_limit=0.25,
        reentry_cooldown_minutes=1,
        cluster_cap=8,
        stop_scale=1.05,
        trail_scale=1.2,
    ),
}
DEFAULT_TIER = "very_high"

PLAYBOOK_STRATEGIES: dict[str, dict[str, str]] = {
    "open_dip_reclaim": {
        "id": "open_dip_reclaim",
        "label": "Opening Dip & VWAP Reclaim",
        "style": "liquidity_reversal",
        "description": "Buys morning washouts below session VWAP that reclaim VWAP on a bullish close (09:35-12:00 ET).",
    },
    "gap_and_go": {
        "id": "gap_and_go",
        "label": "Gap & Go Pullback",
        "style": "catalyst_momentum",
        "description": "Rides overnight gap-up leaders (+0.4% to +5%) after a controlled pullback into VWAP/EMA9 support (09:45-12:00 ET).",
    },
    "squeeze_breakout": {
        "id": "squeeze_breakout",
        "label": "Volatility Squeeze Breakout",
        "style": "volatility_expansion",
        "description": "Triggers on single-bar volume breakouts out of Bollinger-inside-Keltner compression coils (10:00-14:45 ET).",
    },
    "vwap_trend_pullback": {
        "id": "vwap_trend_pullback",
        "label": "VWAP Trend-Day Pullback",
        "style": "intraday_trend",
        "description": "Enters trend-aligned pullbacks to EMA20/VWAP on green trend days with stacked EMAs (10:00-14:45 ET).",
    },
    "ibs_flush_snapback": {
        "id": "ibs_flush_snapback",
        "label": "IBS Exhaustion Snapback",
        "style": "mean_reversion",
        "description": "Scalps 3+ bar down-streaks with deep RSI(2) and low Internal Bar Strength above the intraday trend filter (09:50-14:45 ET).",
    },
}
ALL_STRATEGY_IDS = tuple(PLAYBOOK_STRATEGIES)


@dataclass(frozen=True)
class HighRiskIntradayConfig:
    tier: str
    strategies: tuple[str, ...]
    risk_pct: float
    confluence_boost: float
    max_confluence_risk_pct: float
    max_position_pct: float
    max_positions: int
    max_open_stop_risk: float
    daily_loss_limit: float
    reentry_cooldown_minutes: int
    cluster_cap: int
    stop_scale: float
    trail_scale: float

    def to_dict(self) -> dict:
        out = asdict(self)
        out["strategies"] = list(self.strategies)
        return out


_ALLOWED_PARAM_KEYS = frozenset({
    "tier", "strategies", "risk_pct", "max_position_pct", "max_positions",
    "max_open_stop_risk", "daily_loss_limit",
})


def _finite_number(value, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a number between {low} and {high}.")
    out = float(value)
    if not low <= out <= high:
        raise ValueError(f"{name} must be between {low} and {high}.")
    return out


def _bounded_int(value, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or int(value) != value:
        raise ValueError(f"{name} must be a whole number from {low} to {high}.")
    out = int(value)
    if not low <= out <= high:
        raise ValueError(f"{name} must be from {low} to {high}.")
    return out


def normalize_config(raw: dict | None = None) -> dict:
    """Strictly validate high-risk intraday config (stored in params_json and standing settings)."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("High-risk intraday params must be an object.")
    unknown = sorted(set(raw) - _ALLOWED_PARAM_KEYS)
    if unknown:
        raise ValueError(f"Unknown high-risk intraday params: {', '.join(str(k)[:24] for k in unknown)}.")
    tier_id = str(raw.get("tier", DEFAULT_TIER)).strip().lower()
    if tier_id not in AGGRESSION_TIERS:
        raise ValueError(f"tier must be one of {', '.join(AGGRESSION_TIERS)}.")
    raw_strats = raw.get("strategies")
    if raw_strats is None:
        strategies = list(ALL_STRATEGY_IDS)
    else:
        if not isinstance(raw_strats, (list, tuple)) or not raw_strats:
            raise ValueError("Select at least one high-risk intraday strategy.")
        seen: list[str] = []
        for item in raw_strats:
            name = str(item).strip().lower()
            if name not in PLAYBOOK_STRATEGIES:
                raise ValueError(f"Unknown high-risk intraday strategy: {name[:32]}.")
            if name not in seen:
                seen.append(name)
        strategies = seen

    normalized: dict = {"tier": tier_id, "strategies": strategies}
    if "risk_pct" in raw and raw["risk_pct"] is not None:
        normalized["risk_pct"] = _finite_number(raw["risk_pct"], "risk_pct", 0.005, MAX_RISK_PCT)
    if "max_position_pct" in raw and raw["max_position_pct"] is not None:
        normalized["max_position_pct"] = _finite_number(raw["max_position_pct"], "max_position_pct", 0.05, MAX_POSITION_PCT)
    if "max_positions" in raw and raw["max_positions"] is not None:
        normalized["max_positions"] = _bounded_int(raw["max_positions"], "max_positions", 1, MAX_POSITIONS)
    if "max_open_stop_risk" in raw and raw["max_open_stop_risk"] is not None:
        normalized["max_open_stop_risk"] = _finite_number(
            raw["max_open_stop_risk"], "max_open_stop_risk", 0.02, MAX_OPEN_STOP_RISK,
        )
    if "daily_loss_limit" in raw and raw["daily_loss_limit"] is not None:
        normalized["daily_loss_limit"] = _finite_number(
            raw["daily_loss_limit"], "daily_loss_limit", 0.02, MAX_DAILY_LOSS_LIMIT,
        )
    return normalized


def resolve_config(raw: dict | None = None) -> HighRiskIntradayConfig:
    """Resolve validated params + tier defaults into an immutable HighRiskIntradayConfig."""
    clean = normalize_config(raw)
    tier = AGGRESSION_TIERS[clean["tier"]]
    base_risk = clean.get("risk_pct", tier.risk_pct)
    max_conf = min(MAX_RISK_PCT, max(tier.max_confluence_risk_pct, base_risk * tier.confluence_boost))
    return HighRiskIntradayConfig(
        tier=tier.id,
        strategies=tuple(clean["strategies"]),
        risk_pct=base_risk,
        confluence_boost=tier.confluence_boost,
        max_confluence_risk_pct=max_conf,
        max_position_pct=clean.get("max_position_pct", tier.max_position_pct),
        max_positions=clean.get("max_positions", tier.max_positions),
        max_open_stop_risk=clean.get("max_open_stop_risk", tier.max_open_stop_risk),
        daily_loss_limit=clean.get("daily_loss_limit", tier.daily_loss_limit),
        reentry_cooldown_minutes=tier.reentry_cooldown_minutes,
        cluster_cap=tier.cluster_cap,
        stop_scale=tier.stop_scale,
        trail_scale=tier.trail_scale,
    )


def catalog_payload() -> dict:
    """Server single source of truth exposed on GET /api/automation/options."""
    return {
        "strategy": HIGH_RISK_INTRADAY_STRATEGY,
        "default_tier": DEFAULT_TIER,
        "default_interval": DEFAULT_INTERVAL,
        "intervals": list(SUPPORTED_INTERVALS),
        "tiers": [tier.to_dict() for tier in AGGRESSION_TIERS.values()],
        "strategies": [dict(item) for item in PLAYBOOK_STRATEGIES.values()],
    }


def strategy_exit_profile(primary_strategy: str, horizon: str, config: HighRiskIntradayConfig) -> exits.ExitProfile:
    """Per-strategy tailored intraday/scalp exit profile. Always enforces hard ATR stop + session_close flatten."""
    hz = "scalp" if horizon == "scalp" else "intraday"
    ss = config.stop_scale
    ts = config.trail_scale
    if primary_strategy == "open_dip_reclaim":
        return exits.ExitProfile(
            horizon=hz, stop_atr=round(2.5 * ss, 3), target_atr=2.5, trail_atr=None,
            breakeven_after_r=None, scale_out=(), signal_reversal=False, regime_exit=False,
            max_hold_bars=24 if hz == "intraday" else 30, flatten="session_close",
            event_exit="flatten", event_tighten_atr=0.75,
        )
    if primary_strategy == "gap_and_go":
        return exits.ExitProfile(
            horizon=hz, stop_atr=round(2.4 * ss, 3), target_atr=3.0, trail_atr=round(2.6 * ts, 3),
            breakeven_after_r=None, scale_out=(), signal_reversal=False, regime_exit=False,
            max_hold_bars=None, flatten="session_close", event_exit="flatten", event_tighten_atr=0.75,
        )
    if primary_strategy == "squeeze_breakout":
        return exits.ExitProfile(
            horizon=hz, stop_atr=round(2.2 * ss, 3), target_atr=None, trail_atr=round(2.6 * ts, 3),
            breakeven_after_r=1.5, scale_out=((2.0, 0.35),), signal_reversal=False, regime_exit=False,
            max_hold_bars=None, flatten="session_close", event_exit="flatten", event_tighten_atr=0.75,
        )
    if primary_strategy == "vwap_trend_pullback":
        return exits.ExitProfile(
            horizon=hz, stop_atr=round(2.5 * ss, 3), target_atr=None, trail_atr=round(3.0 * ts, 3),
            breakeven_after_r=None, scale_out=((2.0, 0.35),), signal_reversal=False, regime_exit=False,
            max_hold_bars=None, flatten="session_close", event_exit="flatten", event_tighten_atr=0.75,
        )
    # ibs_flush_snapback (and safe default)
    return exits.ExitProfile(
        horizon=hz, stop_atr=round(2.5 * ss, 3), target_atr=2.5, trail_atr=None,
        breakeven_after_r=None, scale_out=(), signal_reversal=False, regime_exit=False,
        max_hold_bars=20 if hz == "intraday" else 24, flatten="session_close",
        event_exit="flatten", event_tighten_atr=0.75,
    )


# --------------------------------------------------------------------------- causal indicator prep

def _parse_ts(raw) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Bar timestamp must include a timezone.")
    return dt.astimezone(UTC)


MIN_MINUTE_COVERAGE_RATIO = 0.80

_STRATEGY_WINDOWS: dict[str, tuple[dtime, dtime]] = {
    "open_dip_reclaim": (dtime(9, 35), dtime(12, 0)),
    "gap_and_go": (dtime(9, 45), dtime(12, 0)),
    "squeeze_breakout": (dtime(10, 0), dtime(14, 45)),
    "vwap_trend_pullback": (dtime(10, 0), dtime(14, 45)),
    "ibs_flush_snapback": (dtime(9, 50), dtime(14, 45)),
}


def _bar_has_coverage(obs: int | None, exp: int | None) -> bool:
    """Require >=80% minute coverage for multi-minute buckets (4/5 on 5m, 12/15 on 15m, 48/60 on 1h)
    so occasional zero-trade minutes on quieter tickers do not lock out the session, while severely
    truncated buckets remain rejected."""
    if obs is None or exp is None:
        return True
    if exp <= 1:
        return obs >= exp
    return obs >= math.ceil(exp * MIN_MINUTE_COVERAGE_RATIO)


def _normalize_bars(bars: list[dict], candle_timestamp: str) -> list[dict]:
    """Strictly causal bar list up to and including ``candle_timestamp`` (completed bars only)."""
    cutoff_ts = _parse_ts(candle_timestamp)
    out = []
    last_ts = None
    for bar in bars:
        if bar.get("ended") is False:
            continue
        ts = _parse_ts(bar["timestamp"])
        if ts > cutoff_ts:
            continue
        if last_ts is not None and ts <= last_ts:
            raise ValueError("Bars must be strictly increasing in time.")
        o, h, l, c = (risk._num(bar.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or min(o, h, l, c) <= 0:
            continue
        raw_vol = risk._num(bar.get("volume"))
        vol = raw_vol if raw_vol is not None and raw_vol > 0 else None
        obs = bar.get("observed_minutes")
        exp = bar.get("expected_minutes")
        obs_i = int(obs) if isinstance(obs, (int, float)) and not isinstance(obs, bool) else None
        exp_i = int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
        complete = _bar_has_coverage(obs_i, exp_i)
        et = ts.astimezone(EASTERN)
        out.append({
            "timestamp": ts, "et": et, "open": o, "high": max(h, o, c),
            "low": min(l, o, c), "close": c, "volume": vol,
            "observed_minutes": obs_i, "expected_minutes": exp_i, "complete": complete,
        })
        last_ts = ts
    return out


def _ema_series(values: list[float], period: int) -> list[float | None]:
    k = 2.0 / (period + 1)
    out: list[float | None] = []
    seed: list[float] = []
    val: float | None = None
    for x in values:
        if val is None:
            seed.append(x)
            if len(seed) == period:
                val = sum(seed) / period
                out.append(val)
            else:
                out.append(None)
        else:
            val = x * k + val * (1.0 - k)
            out.append(val)
    return out


def _atr_series(bars: list[dict], period: int = 14) -> list[float | None]:
    prev_c: float | None = None
    seed: list[float] = []
    atr: float | None = None
    out: list[float | None] = []
    for b in bars:
        tr = (b["high"] - b["low"]) if prev_c is None else max(
            b["high"] - b["low"], abs(b["high"] - prev_c), abs(b["low"] - prev_c),
        )
        prev_c = b["close"]
        if atr is None:
            seed.append(tr)
            if len(seed) == period:
                atr = sum(seed) / period
        else:
            atr = (atr * (period - 1) + tr) / period
        out.append(atr)
    return out


def _rsi_series(closes: list[float], period: int) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    gs: list[float] = []
    ls: list[float] = []
    ag = al = None
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        g, l = max(d, 0.0), max(-d, 0.0)
        if ag is None:
            gs.append(g)
            ls.append(l)
            if len(gs) == period:
                ag, al = sum(gs) / period, sum(ls) / period
                out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
        else:
            ag = (ag * (period - 1) + g) / period
            al = (al * (period - 1) + l) / period
            out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def _infer_step_minutes(bars: list[dict], interval: str | None = None) -> int:
    if interval in INTERVAL_MINUTES and INTERVAL_MINUTES[interval] <= 60:
        return int(INTERVAL_MINUTES[interval])
    diffs = [
        int(round((b2["timestamp"] - b1["timestamp"]).total_seconds() / 60.0))
        for b1, b2 in zip(bars, bars[1:])
        if b1["et"].date() == b2["et"].date() and 0 < (b2["timestamp"] - b1["timestamp"]).total_seconds() <= 3600
    ]
    return min(diffs) if diffs else 5


def _previous_trading_day(day):
    """Immediately preceding regular NYSE trading day before ``day`` (handles weekends and holidays)."""
    probe = day - timedelta(days=1)
    for _ in range(10):
        if session_bounds(probe) is not None:
            return probe
        probe -= timedelta(days=1)
    return None


def _prepare_context(bars: list[dict], interval: str | None = None) -> dict:
    closes = [b["close"] for b in bars]
    atrs = _atr_series(bars, 14)
    e9 = _ema_series(closes, 9)
    e20 = _ema_series(closes, 20)
    e50 = _ema_series(closes, 50)
    e100 = _ema_series(closes, 100)
    rsi2 = _rsi_series(closes, 2)
    rsi3 = _rsi_series(closes, 3)

    step_min = _infer_step_minutes(bars, interval)
    vwaps: list[float | None] = []
    day_opens: list[float | None] = []
    prev_closes: list[float | None] = []
    rvols: list[float | None] = []
    prior_vols: deque[float] = deque(maxlen=20)
    cur_day = None
    pv = vv = 0.0
    dopen: float | None = None
    pclose: float | None = None
    session_incomplete = False
    last_bar: dict | None = None
    for b in bars:
        day = b["et"].date()
        if day != cur_day:
            if cur_day is not None and last_bar is not None:
                prev_bounds = session_bounds(cur_day)
                expected_prev = _previous_trading_day(day)
                if (prev_bounds is not None and cur_day == expected_prev and last_bar["complete"]
                        and last_bar["timestamp"] + timedelta(minutes=step_min) >= prev_bounds[1]):
                    pclose = last_bar["close"]
                else:
                    pclose = None
            cur_day, pv, vv, session_incomplete = day, 0.0, 0.0, False
            cur_bounds = session_bounds(day)
            if cur_bounds is not None and b["complete"] and b["timestamp"] == cur_bounds[0]:
                dopen = b["open"]
            else:
                dopen = None
        if not b["complete"]:
            session_incomplete = True
            dopen = None
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        vol = b["volume"]
        if b["complete"] and vol is not None and vol > 0:
            pv += tp * vol
            vv += vol
        vwaps.append(pv / vv if (vv > 0 and not session_incomplete) else None)
        day_opens.append(dopen)
        prev_closes.append(pclose)
        if b["complete"] and vol is not None and vol > 0 and len(prior_vols) == 20:
            avg_v = sum(prior_vols) / 20.0
            rvols.append((vol / avg_v) if avg_v > 0 else None)
        else:
            rvols.append(None)
        if b["complete"] and vol is not None and vol > 0:
            prior_vols.append(vol)
        last_bar = b
    return {
        "closes": closes, "atrs": atrs, "e9": e9, "e20": e20, "e50": e50, "e100": e100,
        "rsi2": rsi2, "rsi3": rsi3, "vwaps": vwaps, "day_opens": day_opens,
        "prev_closes": prev_closes, "rvols": rvols,
    }


def _trend_anchor(ctx: dict, i: int) -> float | None:
    """Prefer EMA(100) once warmed up; fall back to EMA(50) when 50..99 bars are available."""
    return ctx["e100"][i] if ctx["e100"][i] is not None else ctx["e50"][i]


# --------------------------------------------------------------------------- 5 causal intraday playbooks

def _eval_open_dip_reclaim(bars: list[dict], ctx: dict) -> tuple[int, float, str]:
    dipped = spiked = False
    cur_day = None
    sig, strength, reason = 0, 0.0, "No opening dip/spike reclaim."
    for i, b in enumerate(bars):
        day = b["et"].date()
        if day != cur_day:
            cur_day, dipped, spiked = day, False, False
        sig, strength, reason = 0, 0.0, "No opening dip/spike reclaim."
        atr = ctx["atrs"][i]
        anchor = _trend_anchor(ctx, i)
        vw = ctx["vwaps"][i]
        if not b["complete"] or atr is None or atr <= 0 or anchor is None or vw is None:
            continue
        clock = b["et"].time()
        if dtime(9, 35) <= clock <= dtime(12, 0):
            if b["low"] < vw - 0.8 * atr and b["close"] < vw:
                dipped = True
            elif dipped and b["close"] > vw and b["close"] > b["open"] and b["close"] > anchor:
                rng = max(b["high"] - b["low"], 1e-9)
                body = max(0.0, (b["close"] - b["open"]) / rng)
                sig = 1
                strength = min(1.0, 0.60 + 0.40 * body)
                reason = f"Reclaimed session VWAP ({vw:.4g}) after morning flush above trend anchor."
                dipped = False
            if b["high"] > vw + 0.8 * atr and b["close"] > vw:
                spiked = True
            elif spiked and b["close"] < vw and b["close"] < b["open"] and b["close"] < anchor:
                rng = max(b["high"] - b["low"], 1e-9)
                body = max(0.0, (b["open"] - b["close"]) / rng)
                sig = -1
                strength = min(1.0, 0.60 + 0.40 * body)
                reason = f"Lost session VWAP ({vw:.4g}) after morning spike below trend anchor."
                spiked = False
    return sig, strength, reason


def _eval_gap_and_go(bars: list[dict], ctx: dict) -> tuple[int, float, str]:
    fired_day = None
    sig, strength, reason = 0, 0.0, "No gap-and-go continuation."
    for i, b in enumerate(bars):
        sig, strength, reason = 0, 0.0, "No gap-and-go continuation."
        day = b["et"].date()
        pc = ctx["prev_closes"][i]
        dopen = ctx["day_opens"][i]
        vw = ctx["vwaps"][i]
        e9, e20, e50, atr = ctx["e9"][i], ctx["e20"][i], ctx["e50"][i], ctx["atrs"][i]
        if (not b["complete"] or pc is None or pc <= 0 or dopen is None or dopen <= 0
                or vw is None or None in (e9, e20, e50, atr) or atr <= 0):
            continue
        gap_pct = (dopen / pc - 1.0) * 100.0
        clock = b["et"].time()
        if fired_day != day and dtime(9, 45) <= clock <= dtime(12, 0):
            if (0.4 <= gap_pct <= 5.0 and b["close"] > vw and b["close"] > e20 and e20 > e50
                    and b["low"] <= max(vw, e9) + 0.25 * atr and b["close"] > b["open"]):
                sig = 1
                strength = min(1.0, 0.65 + 0.07 * min(gap_pct, 5.0))
                reason = f"Gap-up (+{gap_pct:.2f}%) held VWAP/EMA9 pullback and resumed higher."
                fired_day = day
            elif (-5.0 <= gap_pct <= -0.4 and b["close"] < vw and b["close"] < e20 and e20 < e50
                    and b["high"] >= min(vw, e9) - 0.25 * atr and b["close"] < b["open"]):
                sig = -1
                strength = min(1.0, 0.65 + 0.07 * min(abs(gap_pct), 5.0))
                reason = f"Gap-down ({gap_pct:.2f}%) rejected VWAP/EMA9 bounce and broke lower."
                fired_day = day
    return sig, strength, reason


def _eval_squeeze_breakout(bars: list[dict], ctx: dict) -> tuple[int, float, str]:
    win: deque[float] = deque(maxlen=20)
    sq_run = 0
    armed = 0
    sig, strength, reason = 0, 0.0, "No volatility squeeze breakout."
    for i, b in enumerate(bars):
        sig, strength, reason = 0, 0.0, "No volatility squeeze breakout."
        if not b["complete"]:
            win.clear()
            sq_run = 0
            armed = 0
            continue
        c = b["close"]
        atr, mid, e50 = ctx["atrs"][i], ctx["e20"][i], ctx["e50"][i]
        rvol = ctx["rvols"][i]
        vw = ctx["vwaps"][i]
        if len(win) == 20 and atr and atr > 0 and mid is not None and e50 is not None:
            mu = sum(win) / 20.0
            sd = math.sqrt(sum((x - mu) ** 2 for x in win) / 20.0)
            bb_u, bb_l = mu + 2.0 * sd, mu - 2.0 * sd
            kc_u, kc_l = mid + 1.5 * atr, mid - 1.5 * atr
            in_sq = bb_u <= kc_u and bb_l >= kc_l
            # Only a squeeze already armed on strictly prior complete bars may break out on bar i.
            was_armed = armed
            clock = b["et"].time()
            broke = False
            if (was_armed > 0 and vw is not None
                    and rvol is not None and rvol >= 1.2 and dtime(10, 0) <= clock <= dtime(14, 45)):
                if c > max(kc_u, bb_u) and c > vw and c > e50:
                    sig = 1
                    strength = min(1.0, 0.70 + 0.15 * min(rvol - 1.0, 2.0))
                    reason = f"Volatility squeeze broke upward above {max(kc_u, bb_u):.4g} on {rvol:.2f}x volume."
                    armed = 0
                    broke = True
                elif c < min(kc_l, bb_l) and c < vw and c < e50:
                    sig = -1
                    strength = min(1.0, 0.70 + 0.15 * min(rvol - 1.0, 2.0))
                    reason = f"Volatility squeeze broke downward below {min(kc_l, bb_l):.4g} on {rvol:.2f}x volume."
                    armed = 0
                    broke = True
            if in_sq and not broke:
                sq_run += 1
                if sq_run >= 3:
                    armed = 3
            else:
                sq_run = 0
                if not broke and armed > 0:
                    armed -= 1
        win.append(c)
    return sig, strength, reason


def _eval_vwap_trend_pullback(bars: list[dict], ctx: dict) -> tuple[int, float, str]:
    sig, strength, reason = 0, 0.0, "No trend-day VWAP/EMA20 pullback."
    if not bars:
        return sig, strength, reason
    i = len(bars) - 1
    b = bars[i]
    e20, e50, anchor = ctx["e20"][i], ctx["e50"][i], _trend_anchor(ctx, i)
    atr, r3 = ctx["atrs"][i], ctx["rsi3"][i]
    vw, dopen = ctx["vwaps"][i], ctx["day_opens"][i]
    if not b["complete"] or None in (e20, e50, anchor, atr, r3, vw, dopen) or atr <= 0:
        return sig, strength, reason
    clock = b["et"].time()
    if not (dtime(10, 0) <= clock <= dtime(14, 45)):
        return sig, strength, reason
    if (b["close"] > vw and b["close"] > dopen and e20 > e50 >= anchor
            and b["low"] <= e20 + 0.2 * atr and b["close"] > e20 and b["close"] > b["open"] and r3 <= 55.0):
        sig = 1
        strength = min(1.0, 0.62 + 0.38 * max(0.0, (55.0 - r3) / 55.0))
        reason = f"Green trend-day pullback bounced off EMA20 ({e20:.4g}) above VWAP."
    elif (b["close"] < vw and b["close"] < dopen and e20 < e50 <= anchor
            and b["high"] >= e20 - 0.2 * atr and b["close"] < e20 and b["close"] < b["open"] and r3 >= 45.0):
        sig = -1
        strength = min(1.0, 0.62 + 0.38 * max(0.0, (r3 - 45.0) / 55.0))
        reason = f"Red trend-day bounce rejected EMA20 ({e20:.4g}) below VWAP."
    return sig, strength, reason


def _eval_ibs_flush_snapback(bars: list[dict], ctx: dict) -> tuple[int, float, str]:
    sig, strength, reason = 0, 0.0, "No IBS exhaustion snapback."
    if len(bars) < 4:
        return sig, strength, reason
    down = up = 0
    fired_down = fired_up = False
    cur_day = None
    for i, b in enumerate(bars):
        sig, strength, reason = 0, 0.0, "No IBS exhaustion snapback."
        day = b["et"].date()
        if day != cur_day:
            cur_day, down, up, fired_down, fired_up = day, 0, 0, False, False
            continue
        if not b["complete"] or not bars[i - 1]["complete"]:
            down, up, fired_down, fired_up = 0, 0, False, False
            continue
        if b["close"] < bars[i - 1]["close"]:
            down = down + 1
            up = 0
            fired_up = False
        elif b["close"] > bars[i - 1]["close"]:
            up = up + 1
            down = 0
            fired_down = False
        else:
            down = up = 0
            fired_down = fired_up = False
        anchor, atr, r2 = _trend_anchor(ctx, i), ctx["atrs"][i], ctx["rsi2"][i]
        if None in (anchor, atr, r2) or atr <= 0:
            continue
        clock = b["et"].time()
        if not (dtime(9, 50) <= clock <= dtime(14, 45)):
            continue
        rng = max(b["high"] - b["low"], 1e-9)
        ibs = (b["close"] - b["low"]) / rng
        if down >= 3 and not fired_down and ibs <= 0.25 and r2 <= 15.0 and b["close"] > anchor:
            sig = 1
            strength = min(1.0, 0.65 + 0.35 * max(0.0, (15.0 - r2) / 15.0))
            reason = f"{down}-bar flush exhausted (IBS {ibs:.2f}, RSI2 {r2:.1f}) above trend anchor."
            fired_down = True
        elif up >= 3 and not fired_up and ibs >= 0.75 and r2 >= 85.0 and b["close"] < anchor:
            sig = -1
            strength = min(1.0, 0.65 + 0.35 * max(0.0, (r2 - 85.0) / 15.0))
            reason = f"{up}-bar rally exhausted (IBS {ibs:.2f}, RSI2 {r2:.1f}) below trend anchor."
            fired_up = True
    return sig, strength, reason


_EVALUATORS = {
    "open_dip_reclaim": _eval_open_dip_reclaim,
    "gap_and_go": _eval_gap_and_go,
    "squeeze_breakout": _eval_squeeze_breakout,
    "vwap_trend_pullback": _eval_vwap_trend_pullback,
    "ibs_flush_snapback": _eval_ibs_flush_snapback,
}


def evaluate_ensemble(
    bars: list[dict],
    candle_timestamp: str,
    raw_config: dict | None = None,
    *,
    horizon: str = "intraday",
    interval: str | None = None,
) -> dict:
    """Evaluate all enabled custom intraday strategies causally at ``candle_timestamp``."""
    config = resolve_config(raw_config)
    ordered = _normalize_bars(bars, candle_timestamp)
    cutoff_ts = _parse_ts(candle_timestamp)
    if not ordered or ordered[-1]["timestamp"] != cutoff_ts:
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": False,
            "regime": "unknown",
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "explanation": "Completed bar missing for high-risk intraday evaluation.",
            "components": {},
        }
    if not ordered[-1]["complete"]:
        obs = ordered[-1]["observed_minutes"]
        exp = ordered[-1]["expected_minutes"]
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": False,
            "regime": "incomplete",
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "explanation": f"Decision candle has incomplete minute coverage ({obs}/{exp} minutes); skipped.",
            "components": {},
        }
    session_day = ordered[-1]["et"].date()
    session_bars = [b for b in ordered if b["et"].date() == session_day]
    if any(not b["complete"] for b in session_bars):
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": False,
            "regime": "incomplete",
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "explanation": "Current session has incomplete minute coverage on earlier candles; skipped.",
            "components": {},
        }
    cur_bounds = session_bounds(session_day)
    step_min = _infer_step_minutes(ordered, interval)
    step_td = timedelta(minutes=step_min)
    elapsed_min = int(round((ordered[-1]["timestamp"] - cur_bounds[0]).total_seconds() / 60.0)) if cur_bounds else -1
    contiguous = (
        cur_bounds is not None
        and session_bars[0]["timestamp"] == cur_bounds[0]
        and elapsed_min >= 0
        and elapsed_min % step_min == 0
        and len(session_bars) == (elapsed_min // step_min) + 1
        and all((b2["timestamp"] - b1["timestamp"]) == step_td for b1, b2 in zip(session_bars, session_bars[1:]))
    )
    if not contiguous:
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": False,
            "regime": "incomplete",
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "explanation": "Current session has missing candle buckets; skipped.",
            "components": {},
        }
    if len(ordered) < 50:
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": False,
            "regime": "warmup",
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "explanation": f"Warming up high-risk intraday indicators ({len(ordered)}/50 bars).",
            "components": {},
        }

    ctx = _prepare_context(ordered, interval=interval)
    last = ordered[-1]
    vw = ctx["vwaps"][-1]
    e20, e50 = ctx["e20"][-1], ctx["e50"][-1]
    atr = ctx["atrs"][-1]
    rvol = ctx["rvols"][-1]
    regime = "trend_up" if (e20 and e50 and vw is not None and last["close"] > vw and e20 > e50) else (
        "trend_down" if (e20 and e50 and vw is not None and last["close"] < vw and e20 < e50) else "range"
    )

    components: dict[str, dict] = {}
    bullish: list[tuple[float, str, str]] = []
    bearish: list[tuple[float, str, str]] = []
    for name in config.strategies:
        sig, strength, why = _EVALUATORS[name](ordered, ctx)
        components[name] = {"signal": sig, "strength": round(strength, 4), "reason": why}
        if sig > 0:
            bullish.append((strength, name, why))
        elif sig < 0:
            bearish.append((strength, name, why))

    if bullish and bearish:
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": True,
            "regime": regime,
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "vwap": round(vw, 6) if vw is not None else None,
            "atr": round(atr, 6) if atr else None,
            "rvol": round(rvol, 3) if rvol is not None else None,
            "explanation": "Conflicting bullish and bearish high-risk intraday strategies on this candle; skipped.",
            "components": components,
        }

    winners = sorted(bullish or bearish, key=lambda item: (-item[0], item[1]))
    if not winners:
        clock = last["et"].time()
        in_window = any(
            lo <= clock <= hi
            for name in config.strategies
            for lo, hi in (_STRATEGY_WINDOWS[name],)
        )
        if not in_window and config.strategies:
            earliest = min(_STRATEGY_WINDOWS[name][0] for name in config.strategies)
            latest = max(_STRATEGY_WINDOWS[name][1] for name in config.strategies)
            no_setup_msg = (
                f"Outside active playbook entry windows "
                f"({earliest.strftime('%H:%M')}–{latest.strftime('%H:%M')} ET; bar {clock.strftime('%H:%M')} ET)."
            )
        else:
            no_setup_msg = f"No high-risk intraday setup triggered across {len(config.strategies)} active strategies."
        return {
            "strategy": HIGH_RISK_INTRADAY_STRATEGY,
            "candle": candle_timestamp,
            "signal": 0,
            "score": 0.0,
            "ready": True,
            "regime": regime,
            "tier": config.tier,
            "fired": [],
            "primary_strategy": None,
            "confluence": 0,
            "risk_pct": config.risk_pct,
            "max_position_pct": config.max_position_pct,
            "exit_profile": None,
            "vwap": round(vw, 6) if vw is not None else None,
            "atr": round(atr, 6) if atr else None,
            "rvol": round(rvol, 3) if rvol is not None else None,
            "explanation": no_setup_msg,
            "components": components,
        }

    direction = 1 if bullish else -1
    top_strength, primary, top_reason = winners[0]
    fired = [name for _, name, _ in winners]
    confluence = len(fired)
    effective_risk_pct = min(
        config.max_confluence_risk_pct,
        config.risk_pct * (config.confluence_boost if confluence >= 2 else 1.0),
    )
    profile = strategy_exit_profile(primary, horizon, config)
    tag = f"{confluence}-strategy confluence ({', '.join(fired)})" if confluence >= 2 else PLAYBOOK_STRATEGIES[primary]["label"]
    return {
        "strategy": HIGH_RISK_INTRADAY_STRATEGY,
        "candle": candle_timestamp,
        "signal": direction,
        "score": round(direction * top_strength, 4),
        "ready": True,
        "regime": regime,
        "tier": config.tier,
        "fired": fired,
        "primary_strategy": primary,
        "confluence": confluence,
        "risk_pct": round(effective_risk_pct, 6),
        "max_position_pct": config.max_position_pct,
        "exit_profile": profile.to_dict(),
        "vwap": round(vw, 6) if vw is not None else None,
        "atr": round(atr, 6) if atr else None,
        "rvol": round(rvol, 3) if rvol is not None else None,
        "explanation": f"{tag}: {top_reason}",
        "components": components,
    }
