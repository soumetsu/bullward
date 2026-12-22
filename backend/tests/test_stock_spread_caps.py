"""Price-scaled stock spread caps (Prompt 87 Gate A1): the cap is basis points of mid, by horizon, with no fixed
dollar ceiling, and never looser in basis points than the previous rule for cheap stocks."""
import pytest

from backend import risk


def _codes(bid, ask, horizon):
    quote = {"bid": bid, "ask": ask, "bid_size": 5, "ask_size": 5}
    return {r.code for r in risk.check_spread(quote, risk.stock_limits_for(horizon))[0]}


@pytest.mark.parametrize("horizon,bps", [("scalp", 5), ("intraday", 10), ("swing", 25)])
def test_cap_is_basis_points_of_mid(horizon, bps):
    assert risk.STOCK_SPREAD_BPS[horizon] == bps
    mid = 800.0
    inside = mid * bps / 10_000 * 0.9
    outside = mid * bps / 10_000 * 1.1
    assert not _codes(mid - inside / 2, mid + inside / 2, horizon)
    assert "spread_pct_too_wide" in _codes(mid - outside / 2, mid + outside / 2, horizon)


def test_high_priced_stock_is_not_held_to_five_cents():
    # A $900 stock with a 20-cent spread is 2.2 bps: the old $0.05 cap rejected it; the scaled scalp cap accepts it.
    assert not _codes(899.90, 900.10, "scalp")
    assert not _codes(899.90, 900.10, "intraday")


def test_cheap_stock_is_never_looser_than_before():
    # $10 stock, one-cent spread = 10 bps: scalp (5 bps) still rejects, as the old 5 bps rule did.
    assert "spread_pct_too_wide" in _codes(9.995, 10.005, "scalp")
    assert not _codes(9.995, 10.005, "intraday")


def test_unknown_horizon_uses_the_strictest_cap():
    assert risk.stock_limits_for(None) is risk.STOCK_LIMITS
    assert risk.stock_limits_for("long_term") is risk.STOCK_LIMITS


def test_options_keep_both_dollar_and_percent_caps():
    assert risk.OPTION_LIMITS.max_spread_abs == 0.50
    assert risk.ZERO_DTE_LIMITS.max_spread_abs == 0.10
