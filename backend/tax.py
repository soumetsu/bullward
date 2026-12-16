"""Flat after-tax model for strategy evaluation (research only; not tax advice).

Rule (Wave 7 shared contract):
* One flat rate (default 0.35) applies to the NET gain of the evaluated period.
* Losses offset gains inside the same period.
* There is no credit, refund or carry-forward when the period's net is negative: tax is 0.

    tax = rate x max(0, sum(pnls))
    after_tax = net - tax

``per_fold`` applies the rule to each walk-forward test fold on its own (each fold is its own
period); ``aggregate_oos`` applies it once to the whole concatenated out-of-sample window, which is
the figure the scorecard gate uses. The per-fold sum is reported alongside because it is never
smaller than the aggregate tax (losing folds earn no credit), so it is the more conservative view.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

DEFAULT_TAX_RATE = 0.35
MIN_TAX_RATE = 0.0
MAX_TAX_RATE = 0.8


def validate_rate(rate) -> float:
    """Return ``rate`` as a float in [0, 0.8] or raise ValueError."""
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate):
        raise ValueError("Tax rate must be a number.")
    if not MIN_TAX_RATE <= rate <= MAX_TAX_RATE:
        raise ValueError(f"Tax rate must be between {MIN_TAX_RATE:g} and {MAX_TAX_RATE:g}.")
    return float(rate)


def _clean(pnls: Iterable) -> list[float]:
    values = []
    for value in pnls:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("P&L values must be finite numbers.")
        values.append(float(value))
    return values


def after_tax(pnls: Iterable[float], rate: float = DEFAULT_TAX_RATE) -> dict:
    """{"net", "tax", "after_tax"} for one period: tax = rate x max(0, net); no credit on a net loss."""
    rate = validate_rate(rate)
    net = math.fsum(_clean(pnls))
    tax = rate * net if net > 0 else 0.0
    return {"net": net, "tax": tax, "after_tax": net - tax}


def per_fold(fold_pnls: Iterable[Iterable[float]], rate: float = DEFAULT_TAX_RATE) -> list[dict]:
    """The rule applied to each fold separately (each fold treated as its own tax period)."""
    rate = validate_rate(rate)
    return [after_tax(pnls, rate) for pnls in fold_pnls]


def aggregate_oos(fold_pnls: Iterable[Iterable[float]], rate: float = DEFAULT_TAX_RATE) -> dict:
    """Tax on the whole out-of-sample window (losses in one fold offset gains in another).

    Returns {"net", "tax", "after_tax", "folds": [per-fold dicts], "per_fold_tax_sum"}."""
    rate = validate_rate(rate)
    folds = [_clean(pnls) for pnls in fold_pnls]
    total = after_tax([value for pnls in folds for value in pnls], rate)
    fold_results = [after_tax(pnls, rate) for pnls in folds]
    return {**total, "folds": fold_results, "per_fold_tax_sum": math.fsum(item["tax"] for item in fold_results)}
