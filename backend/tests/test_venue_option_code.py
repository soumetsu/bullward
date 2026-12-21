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


def test_sell_profit_uses_broker_basis_and_survives_refresh():
    code = "SLV261218C00038000"
    before = {"broker_orders": [], "position_details": [
        {"symbol": code, "shares": 3, "basis": "375", "instrument": "OPTION"},
    ]}
    sale = {"ref": "sale", "code": code, "status": "filled", "side": "SELL", "price": "1.50", "qty": "2"}
    after = {"broker_orders": [sale], "position_details": [{"symbol": code, "shares": 1}]}
    venues._keep_sell_profit(after, before)
    assert sale["realized_pnl"] == "50.00"
    refreshed = {key: value for key, value in sale.items() if key != "realized_pnl"}
    venues._keep_sell_profit({"broker_orders": [refreshed]}, after)
    assert refreshed["realized_pnl"] == "50.00"


def test_sell_profit_requires_an_unambiguous_quantity_change():
    code = "SLV"
    before = {"broker_orders": [], "position_details": [{"symbol": code, "shares": 3, "basis": "375"}]}
    sale = {"ref": "sale", "code": code, "status": "filled", "side": "SELL", "price": "150", "qty": "2"}
    venues._keep_sell_profit({"broker_orders": [sale], "position_details": []}, before)
    assert "realized_pnl" not in sale
