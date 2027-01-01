"""Session-matched, after-cost SPY comparisons for the Lab and order-free Arena.

Rows contain a single regular-session closing mark per trading date. Equity is
already net of trading and API costs. SPY starts at the same session's first
open, as fractional shares, reinvesting ex-distributions at the close. All
percentage fields are percentage points. Diagnostic returns cannot arm a run.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from math import isfinite, prod
from statistics import stdev

from .tax import DEFAULT_TAX_RATE, after_tax
from .timeframes import session_bounds

MIN_FORWARD = 126
FIRST_LOOK = 20
MIN_MONTHS = 60
TRAIL_MONTHS = 36


class SpyLedger:
    """Observe one or more marks per session, in order. Actions apply once.

    A split factor of 1 denotes shares already on the price feed's split
    basis. Never pass the unadjusted factor for split-adjusted candles.
    """

    def __init__(self, starting_equity: float, first_open: float):
        if not all(isfinite(x) and x > 0 for x in (starting_equity, first_open)):
            raise ValueError("SPY needs a positive opening price and starting balance.")
        self.shares = self.price_shares = starting_equity / first_open
        self.day = None
        self.receivable = 0.0
        self.closed = False

    def mark(self, day: str, close: float, *, dividend=0., split=1., final=True):
        """Return (total-return value, price-only value) on this trading date."""
        if not (isfinite(close) and close > 0 and isfinite(dividend) and dividend >= 0
                and isfinite(split) and split > 0):
            raise ValueError("Invalid SPY observation.")
        if self.day != day:
            if self.day is not None:
                if day < self.day or not self.closed:
                    raise ValueError("SPY marks require ordered, closed sessions.")
                self.shares *= split
                self.price_shares *= split
                self.receivable = self.shares * dividend
            # Bought at today's open. Neither an earlier split nor a dividend
            # with today's ex-date belongs to that first purchase.
            self.day = day
            self.closed = False
        elif self.closed:
            raise ValueError("Duplicate closing SPY mark.")
        if final:
            self.shares += self.receivable / close
            self.receivable = 0.
            self.closed = True
        return self.shares * close + self.receivable, self.price_shares * close


def _dd(values, initial):
    peak, worst = initial, 0.
    for value in values:
        peak = max(peak, value)
        worst = max(worst, 1. - value / peak)
    return worst * 100


def _returns(values, initial):
    return [b / a - 1 if a > 0 else 0. for a, b in zip([initial, *values], values)]


@lru_cache(maxsize=64)
def _year_sessions(year):
    day = date(year, 1, 1)
    days = []
    while day.year == year:
        if session_bounds(day):
            days.append(day)
        day += timedelta(days=1)
    return tuple(days)


def _month(day):
    return 12 * day.year + day.month - 1


def _pct(value):
    return round(100 * (value - 1), 5)


def _roll(dates, values, spy, initial, sessions):
    """Only count full calendar months and compare exact 36-month endpoints."""
    bounds = {}
    for day in sessions:
        num = _month(day)
        bounds.setdefault(num, [day, day])[1] = day
    first, last = _month(dates[0]), _month(dates[-1])
    marks = {_month(day): (a, b) for day, a, b in zip(dates, values, spy)
             if day == bounds.get(_month(day), (None, None))[1]}
    if first in bounds and bounds[first][0] == dates[0]:
        marks[first - 1] = (initial, initial)
    windows = []
    for key in range(first + TRAIL_MONTHS - 1, last + 1):
        lo = key - TRAIL_MONTHS
        if key not in marks or lo not in marks or min(marks[lo]) <= 0:
            continue
        a, b = (v / old for v, old in zip(marks[key], marks[lo]))
        windows.append(dict(end=bounds[key][1].isoformat(), return_pct=_pct(a),
                            spy_return_pct=_pct(b), excess_pp=round(100 * (a - b), 5), won=a > b + 1e-12))
    return windows


def report(rows, starting_equity, *, coverage_errors=(), forward=False, tax_rate=DEFAULT_TAX_RATE):
    """Score ordered daily {date, equity, spy_equity, spy_price_equity} rows.

    The last two keys are dollars on the same starting balance. Missing quotes
    invalidate comparisons for the whole sample, never shorten it silently.
    A row with counted=False stays in every return and drawdown, but is no evidence session.
    """
    errors = list(dict.fromkeys(map(str, coverage_errors)))
    counted = sum(r.get("counted", True) for r in rows)
    result = dict(status="insufficient_data", evidence="forward" if forward else "research",
                  sessions=counted, blockers=errors, checks={}, rolling=[], rolling_win_pct=None,
                  automatic_promotion=False, ready_for_human_review=False)
    if not rows:
        errors.append("Waiting for a matched closing session.")
        return result
    if not isfinite(starting_equity) or starting_equity <= 0:
        raise ValueError("Expected positive starting equity.")
    dates = [date.fromisoformat(str(r["date"])) for r in rows]
    if any(a >= b for a, b in zip(dates, dates[1:])):
        raise ValueError("Use one ordered closing mark per date.")
    result.update(start_date=str(dates[0]), end_date=str(dates[-1]))
    if any(not isinstance(r.get(k), (int, float)) or not isfinite(r[k]) or
           (r[k] < 0 if k == "equity" else r[k] <= 0)
           for r in rows for k in ("equity", "spy_equity", "spy_price_equity")):
        errors.append("Missing or invalid portfolio or SPY mark.")
        return result
    sessions = [d for y in range(dates[0].year, dates[-1].year + 1) for d in _year_sessions(y)]
    expected = [d for d in sessions if dates[0] <= d <= dates[-1]]
    if dates != expected:
        errors.append("Missing or non-trading dates in the session series.")
    values, spy, prices = ([r[k] for r in rows] for k in ("equity", "spy_equity", "spy_price_equity"))
    windows = _roll(dates, values, spy, starting_equity, sessions)
    # A fold boundary never resets the account. Omit incomplete calendar years.
    annual = []
    for year in range(dates[0].year, dates[-1].year + 1):
        full = _year_sessions(year)
        if full and full[0] in dates and full[-1] in dates:
            left, right = dates.index(full[0]), dates.index(full[-1])
            a = values[left - 1] if left else starting_equity
            b = spy[left - 1] if left else starting_equity
            if a > 0 and b > 0:
                annual.append(dict(year=year, return_pct=_pct(values[right] / a),
                                   spy_return_pct=_pct(spy[right] / b)))
    result["annual"] = annual
    years = ((dates[-1] - dates[0]).days + 1) / 365.2425
    # Avoid annualizing brief runs or presenting a few trading days as a year.
    ann = (lambda x: (x / starting_equity) ** (1 / years) - 1) if years >= .99 else None
    spread = (ann(values[-1]) - ann(spy[-1])) * 100 if ann else None
    dd, spy_dd = _dd(values, starting_equity), _dd(spy, starting_equity)
    wins = sum(w["won"] for w in windows)
    checks = dict(coverage=not errors, five_years=len(windows) >= MIN_MONTHS - TRAIL_MONTHS + 1,
                  excess_cagr=spread is not None and spread >= 1 - 1e-10,
                  consistency=bool(windows) and wins * 10 >= len(windows) * 7,
                  drawdown=dd <= min(20., spy_dd) + 1e-10)
    # An ex-post comparison only. Never use this weight for sizing or qualification.
    active_returns, spy_returns = _returns(values, starting_equity), _returns(spy, starting_equity)
    benchmark_vol = stdev(spy_returns) if len(rows) > 1 else 0.
    weight = min(1., stdev(active_returns) / benchmark_vol) if benchmark_vol else None
    result.update(checks=checks, rolling=windows, rolling_wins=wins, rolling_count=len(windows),
                  rolling_win_pct=round(wins * 100 / len(windows), 3) if windows else None,
                  return_pct=_pct(values[-1] / starting_equity), spy_return_pct=_pct(spy[-1] / starting_equity),
                  spy_price_return_pct=_pct(prices[-1] / starting_equity),
                  cagr_pct=round(ann(values[-1]) * 100, 5) if ann else None,
                  spy_cagr_pct=round(ann(spy[-1]) * 100, 5) if ann else None,
                  excess_cagr_pp=round(spread, 5) if ann else None,
                  drawdown_pct=round(dd, 5), spy_drawdown_pct=round(spy_dd, 5),
                  risk_matched_spy_weight=weight,
                  risk_matched_return_pct=_pct(prod(1 + weight * x for x in spy_returns))
                  if weight is not None else None,
                  tax_scenario=dict(rate=tax_rate,
                                    portfolio=after_tax([values[-1] - starting_equity], tax_rate),
                                    spy=after_tax([spy[-1] - starting_equity], tax_rate)))
    if checks["coverage"] and checks["five_years"]:
        result["status"] = "meets_targets" if all(checks.values()) else "below_targets"
    if forward:
        result["ends_on_outage"] = not rows[-1].get("counted", True)
        result["forward_checks"] = dict(coverage=checks["coverage"], matched_days=counted >= MIN_FORWARD,
                                        ahead_of_spy=values[-1] > spy[-1], drawdown=checks["drawdown"])
        result["progress_visible"] = counted >= FIRST_LOOK
    return result


def review(research, forward, *, strategy_checks, matched_version):
    """Human review only. All evidence must come from the same frozen policy."""
    checks = {
        "same_frozen_policy": matched_version is True,
        "historical_screen": research.get("evidence") == "research" and research.get("status") == "meets_targets",
        "prospective": forward.get("evidence") == "forward" and not forward.get("ends_on_outage") and all(
            forward.get("forward_checks", {}).get(key) is True
            for key in ("coverage", "matched_days", "ahead_of_spy", "drawdown")),
        "strategy_scorecards": bool(strategy_checks) and all(x is True for x in strategy_checks.values()),
    }
    return {"ready_for_human_review": all(checks.values()), "checks": checks, "automatic_promotion": False,
            "long_term_forward_verified": checks["prospective"] and forward.get("status") == "meets_targets"}
