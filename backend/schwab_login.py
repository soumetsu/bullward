"""Browser sign-in to Schwab, tied to the profile that started it (Prompt 87 C-be).

The workstation holds one Schwab login, and the linked LIVE accounts are read with it. So a sign-in is finished only for the
profile and session that opened it, and only if no other profile has connected Schwab in the meantime. Schwab is asked for
the token without holding a lock; everything is then checked again, under the provider's turn, before the token is saved."""
import asyncio
from dataclasses import dataclass, field
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

from . import auth, live_accounts, schwab
from .brokers.service import get_service

OPEN_SECONDS = 900
AGAIN = "Login state did not match. Start the Schwab login again."


class Refused(schwab.SchwabError):
    """This workstation, not Schwab, refused the sign-in: ``status`` is the answer of the paste route."""


@dataclass(frozen=True)
class Caller:
    path: object
    profile: str
    session: str = field(repr=False)
    at: float = field(default_factory=time.monotonic)


_open: dict[str, Caller] = {}       # OAuth state -> who started that sign-in


def _state(url):
    return (parse_qs(urlsplit((url or "").strip()).query).get("state") or [""])[0]


def begin(client, caller):
    """The address of Schwab's sign-in page."""
    url = client.authorize_url()
    for state in [state for state, old in _open.items() if caller.at - old.at > OPEN_SECONDS]:
        del _open[state]
    _open[_state(url)] = caller
    return url


def cancel_others(profile):
    """This profile connected Schwab: a sign-in another profile has open can no longer be finished."""
    for state in [state for state, caller in _open.items() if caller.profile != profile]:
        del _open[state]


def _take_over(caller, state):
    """Everything that can refuse the new login comes first; only then the old login loses its owner. True if this profile
    has Schwab connected (it renews its own login)."""
    def still_open():
        if state not in _open:
            raise Refused(AGAIN, 400)

    try:
        auth.require_live_session(caller.path, caller.session, caller.profile)
        return live_accounts.replace_login(caller.path, caller.profile, "schwab", still_open)
    except auth.AuthError as error:
        raise Refused(str(error), error.status) from None
    except HTTPException as error:
        raise Refused(error.detail, error.status_code) from None


async def finish(client, url, caller=None):
    """Exchange the redirect's code and save the login. ``caller`` is who pasted the address; it must be the profile that
    started the sign-in. The loopback listener has none and acts for whoever started it."""
    state = _state(url)
    started = _open.get(state)
    if started is None or (caller and caller.profile != started.profile):
        raise Refused(AGAIN, 400)
    record = await client.exchange(url)
    async with live_accounts.turns["schwab"]:
        connected = await asyncio.to_thread(_take_over, caller or started, state)
        _open.pop(state, None)
        try:
            client.complete(record)
        finally:        # also after a failed save, which leaves the login without an owner. No await since ``complete``
            live_accounts.login_changed("schwab")
            get_service().reset("schwab")       # the brokerage reader drops what it knew of the old login
            if not connected:
                get_service().forget("schwab")  # and asks nothing with the new one until its owner connects
        await asyncio.to_thread(live_accounts.own_login, started.path, started.profile, "schwab")
    from . import daily_history_sync
    daily_history_sync.wake(clear_auth_backoff=True)
    return client.status()


class Listener:
    """What ``schwab_callback`` hands the redirect to. One listener serves every open sign-in."""

    def __init__(self, client):
        self.client = client

    async def authorize(self, url):
        return await finish(self.client, url)
