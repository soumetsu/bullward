"""Webull production orders: not approved for this app, so nothing here sends anything. Only ``live_execution`` may import
this module, like the Schwab one."""

UNAVAILABLE = "Webull live trading is not available for this account."


class WebullOrders:
    provider = "webull"

    def __init__(self, _identities=None):
        pass

    async def place(self, *_):
        raise PermissionError(UNAVAILABLE)

    cancel = preview = place
