"""Trading hours of a manual paper stock order: when it may fill, and what Webull calls that."""
from .timeframes import trading_bounds

REGULAR, EXTENDED, ALL_DAY = "regular", "extended", "all_day"
SESSIONS = {REGULAR: ("RTH",), EXTENDED: ("RTH", "PRE", "ATH"), ALL_DAY: ("RTH", "PRE", "ATH", "OVN")}
# Webull's support_trading_session. NIGHT (overnight only) is not offered: ALL_DAY contains it.
WEBULL = {REGULAR: "CORE", EXTENDED: "ALL", ALL_DAY: "ALL_DAY"}
FROM_WEBULL = {"ALL": EXTENDED, "ALL_DAY": ALL_DAY, "NIGHT": "overnight"}
NAMES = {REGULAR: "regular hours", EXTENDED: "extended hours", ALL_DAY: "24 hours"}


def trades(hours, moment):
    """Whether a trade at ``moment`` lies inside these hours."""
    bounds = (trading_bounds(moment, session) for session in SESSIONS[hours])
    return any(found and found[0] <= moment < found[1] for found in bounds)


def check(hours, order_type, *, replay=False):
    """The rules real brokers share: only a limit order trades outside regular hours. None keeps an order without hours."""
    if hours is None:
        return
    if hours not in SESSIONS:
        raise ValueError("Unknown trading hours.")
    if replay or order_type == "market":
        raise ValueError("Trading hours apply to limit and stop orders in a live paper account.")
    if order_type == "stop" and hours != REGULAR:
        raise ValueError("Stop orders work in regular hours only. Use a limit order for extended hours or 24 hours.")
