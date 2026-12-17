"""Webull paper reports option positions/orders with the underlying in `symbol` and contract details on legs."""
import pytest

from backend import venues


def test_option_code_from_position_leg():
    position = {"symbol": "SLV", "instrument_type": "OPTION", "legs": [{
        "symbol": "SLV", "option_type": "CALL", "option_expire_date": "2026-12-18", "option_exercise_price": "38"}]}
    assert venues.option_code(position) == "SLV261218C00038000"


def test_option_code_from_order_leg_with_fractional_strike():
    order = {"symbol": "SPY", "option_symbol": None, "instrument_type": "OPTION", "legs": [{
        "symbol": "SPY", "option_type": "PUT", "option_expire_date": "2026-12-16", "strike_price": "585.50"}]}
    assert venues.option_code(order) == "SPY261216P00585500"


def test_option_code_prefers_explicit_occ_symbol():
    assert venues.option_code({"option_symbol": "QQQ261218C00500000"}) == "QQQ261218C00500000"


def test_option_code_rejects_multi_leg():
    with pytest.raises(ValueError):
        venues.option_code({"symbol": "SLV", "legs": [{}, {}]})
