"""Trading hours of a paper stock order: when it may fill, and what Webull calls that."""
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


def session_trade(traded, moment):
    """Whether ``moment`` lies in regular hours and ``traded`` in the same session, so a market order may take that trade."""
    bounds = trading_bounds(moment)
    return bool(bounds and bounds[0] <= moment < bounds[1] and bounds[0] <= traded < bounds[1])


def may_fill(order_type, hours, traded, submitted):
    """Whether a local order sent at ``submitted`` may fill on a trade made at ``traded``. A market order, and a stop, which
    becomes one, fill in regular hours only: in the session they were sent in or a later one. A limit order without hours
    is automation's entry, which has its own time rules."""
    if hours:
        return traded >= submitted and trades(hours, traded)
    if order_type == "limit":
        return True
    bounds = trading_bounds(traded)
    return bool(bounds and bounds[0] <= traded < bounds[1] and submitted < bounds[1])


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
