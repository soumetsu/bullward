"""The sign-in to Webull's production accounts from the LIVE page, tied to the profile that started it.

Webull has no sign-in page. Bullward asks it for an access token, Webull sends a request to the owner's phone, and the token
works once they approve it there within 5 minutes. Only the owner's press starts this, never a page load, a retry or a
restart: Webull locks token creation for the whole account after 100 approvals that failed in a day, and any request
during that lock begins its 24 hours anew. So the lock is kept in a file, also over a restart.

The waiting token stays in this process; the page learns the state and the time left. Only the two token paths are asked
here. What the saved token is used for is ``brokers/webull_live``'s own list of reads."""
import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
import math
import re
import time
from uuid import uuid4

from fastapi import HTTPException
import httpx2 as httpx

from . import live_accounts, settings
from .brokers import redaction, webull_live
from .brokers.service import get_service
from .schwab import write_token_file
from .webull import HOST, signed_headers

ORIGIN = f"https://{HOST}"
CREATE, CHECK = "/auth/tokens/create", "/auth/tokens/check"
OPEN_SECONDS = 300          # Webull's own limit for the approval
ASK_SECONDS = 4             # Webull allows 10 requests in 10 seconds; the page asks every 5
LOCKED, LOCK_SECONDS = "VERIFY_FAILURE_EXCEED_LIMIT", 86400
MAX_BYTES = 65536
TIMEOUT = httpx.Timeout(10.0, connect=4.0)
SETTINGS = ("WEBULL_LIVE_APP_KEY", "WEBULL_LIVE_APP_SECRET")
# What a 401 means, by the words of Webull's FAQ (question 13).
REJECTED = (
    ("invalid credentials", "Webull does not know this app key for real accounts. A paper key does not work here, and a key that "
                            "was reset on webull.com stops at once. Check WEBULL_LIVE_APP_KEY in .env."),
    ("x-signature", "Webull knows the app key, but the secret does not match it. Check WEBULL_LIVE_APP_SECRET in .env for a "
                    "missing or extra character, or the secret of another key."),
    ("x-timestamp", "Webull says that this computer's clock is wrong. Set it to automatic time and try again."),
)
_transport = None           # test hook
log = logging.getLogger(__name__)


@dataclass(eq=False)
class Attempt:
    profile: str
    credentials: tuple[str, str] = field(repr=False)
    started: float
    token: str = field(default="", repr=False)      # empty while Webull is being asked for it
    asked: float = 0.0


_open: Attempt | None = None
_locked_at = 0.0            # beside the file, in case that cannot be written


def _credentials():
    return tuple(settings.setting(name) for name in SETTINGS)


def _answer(state, message="", left=None):
    return dict(state=state, message=message, seconds_left=left, signed_in=webull_live.signed_in(time.time()))


def _waiting(attempt, message=""):
    return _answer("waiting", message, max(0, round(OPEN_SECONDS - (time.monotonic() - attempt.started))))


def _close(attempt):
    global _open
    if _open is attempt:
        _open = None


def cancel(profile):
    """This profile disconnects or gives up Webull: an approval that still comes must not bring it back."""
    if _open and _open.profile == profile:
        _close(_open)


def _lock_file():
    path = webull_live.token_path()
    return path.with_name(path.name + ".lock")


def lock_left():
    """Hours left of Webull's lock, or 0. It began when the file was written."""
    try:
        began = max(_locked_at, _lock_file().stat().st_mtime)
    except OSError:
        began = _locked_at
    return max(0, math.ceil((began + LOCK_SECONDS - time.time()) / 3600))


def note_lock():
    global _locked_at
    _locked_at = time.time()
    try:
        write_token_file(_lock_file(), {"locked": True})
    except OSError as error:
        log.error("Webull's lock could not be noted (%s).", type(error).__name__)


async def start(path, profile):
    """Ask Webull for a token. A second press while one is waiting starts no second request on the phone."""
    global _open
    if not live_accounts.configured("webull"):
        raise HTTPException(409, "Webull is not set up in the backend yet.")
    if settings.setting(SETTINGS[0]) == settings.setting("WEBULL_PAPER_API_KEY"):
        raise HTTPException(409, "WEBULL_LIVE_APP_KEY in .env is the key of your Webull paper account. The live sign-in needs the "
                                 "production key.")
    await asyncio.to_thread(live_accounts.require_connectable, path, profile, "webull")
    now = time.monotonic()      # no await from here until the attempt is noted
    if _open and now - _open.started < OPEN_SECONDS:
        if _open.profile != profile:
            raise HTTPException(409, "Another profile is signing in to Webull right now.")
        return _waiting(_open)
    if hours := lock_left():
        raise HTTPException(502, _locked(hours))
    attempt = _open = Attempt(profile, _credentials(), now)
    try:
        code, body = await _ask(CREATE, {}, attempt)        # an empty object, as in scripts/verify_webull.py, which Webull took
        if _open is not attempt:
            return _answer("none")
        token, expires, status = _read(code, body)
        if status == "PENDING":
            attempt.token = token
            return _waiting(attempt)
        if status != "NORMAL":
            raise HTTPException(502, "Webull did not start the sign-in. Try again.")
        await _save(path, attempt, token, expires)
    finally:
        if not attempt.token:
            _close(attempt)
    return _answer("approved")


async def check(path, profile):
    """Where this profile's sign-in stands. Asks Webull only while one is waiting; saves the token once it is approved."""
    attempt = _open
    if attempt is None or attempt.profile != profile:
        return _answer("none")
    now = time.monotonic()
    if not attempt.token or now - attempt.asked < ASK_SECONDS:
        return _waiting(attempt)
    attempt.asked, late = now, now - attempt.started >= OPEN_SECONDS       # late: an approval in the last seconds still counts
    code, body = await _ask(CHECK, {"token": attempt.token}, attempt)
    if _open is not attempt:        # another tab was told, or it was cancelled
        return _answer("none")
    if (code == 0 or code == 429 or code >= 500) and not late:
        return _waiting(attempt, "Webull did not answer. Bullward asks again.")
    try:
        token, expires, status = _read(code, body)
        if status == "PENDING" and not late:
            return _waiting(attempt)
        _close(attempt)
        if status != "NORMAL":
            return _answer("ended", "The request was not approved in time, or it was declined. Sign in again for a new one.")
        await _save(path, attempt, token, expires)
    finally:
        if code != 200 or late:
            _close(attempt)
    return _answer("approved")


async def _save(path, attempt, token, expires):
    """The approved token becomes the login of the profile that asked for it, if nobody else took Webull meanwhile."""
    asked = live_accounts.changes["webull"]
    async with live_accounts.turns["webull"]:
        if live_accounts.changes["webull"] != asked:
            raise HTTPException(409, "The Webull connection changed in the meantime. Sign in again.")
        if _credentials() != attempt.credentials:
            raise HTTPException(409, "The Webull key was changed in the meantime. Sign in again.")
        await asyncio.to_thread(live_accounts.require_connectable, path, attempt.profile, "webull")
        await asyncio.to_thread(live_accounts.own_login, path, attempt.profile, "webull")
        connected = (await asyncio.to_thread(live_accounts.login, path, "webull"))[1]
        write_token_file(webull_live.token_path(), {"token": token, "expires_at": expires, "status": "NORMAL"})
        live_accounts.login_changed("webull")
        get_service().reset("webull")           # the reader starts anew with this login, also after rejected ones
        if not connected:
            get_service().forget("webull")      # and asks nothing with it until its owner connects


async def _ask(path, body, attempt):
    """(HTTP status, the JSON object of the answer). Status 0: no answer."""
    key, secret = attempt.credentials
    redaction.guard_http_logs()
    redaction.register(key, secret)
    content = json.dumps(body, separators=(",", ":")).encode()
    headers = signed_headers(path, {}, key, secret, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), uuid4().hex, content)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport, follow_redirects=False, trust_env=False) as http:
            response = await http.post(ORIGIN + path, content=content, headers={**headers, "content-type": "application/json"})
        data = json.loads(response.content) if len(response.content) <= MAX_BYTES else None
    except httpx.HTTPError:
        return 0, {}
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    if data.get("error_code") == LOCKED:        # noted here, so that a sign-in cancelled meanwhile counts too
        note_lock()
    return response.status_code, data


def _words(body):
    """Webull's own sentence about a refusal, without anything secret in it, or nothing."""
    text = body.get("message")
    text = " ".join(redaction.redact(text).split())[:200] if isinstance(text, str) else ""
    return f' Webull says: "{text}"' if text else ""


def _read(code, body):
    """(token, its end in epoch ms or None, status) of a good answer. Anything else is the error the owner should see."""
    reason = body.get("error_code") if isinstance(body.get("error_code"), str) else ""
    words = "" if code == 200 else _words(body)
    if code != 200:
        log.warning("Webull refused the sign-in: HTTP %s.%s", code, words)
    if reason == LOCKED:
        raise HTTPException(502, _locked(24))
    if reason == "NO_AVAILABLE_DEVICE":
        raise HTTPException(502, "Webull found no trusted phone. Open the newest Webull app with the user that owns the API "
                                 "key, check Account & Security, Two-Factor Authentication, then sign in again.")
    if code == 0:
        raise HTTPException(502, "Webull did not answer. If a request from this attempt still reaches your phone, ignore it "
                                 "and sign in again.")
    if code == 401:
        meaning = next((meaning for part, meaning in REJECTED if part in words.lower()),
                       f"Webull rejected the key, its signature or this computer's clock. Check {' and '.join(SETTINGS)} in .env.")
        raise HTTPException(502, meaning + words)
    if code == 429:
        raise HTTPException(502, "Webull asks to wait. Try again in a minute.")
    if code != 200:
        shown = f", {reason}" if re.fullmatch(r"[A-Z][A-Z_]{2,60}", reason) else ""
        raise HTTPException(502, f"Webull refused the sign-in (HTTP {code}{shown}).{words}")
    token, status = body.get("token"), body.get("status")
    if not isinstance(token, str) or not webull_live.TOKEN.fullmatch(token) or not isinstance(status, str):
        raise HTTPException(502, "Webull returned an unreadable answer. Try again.")
    redaction.register(token)
    end = body.get("expires_at", body.get("expires"))       # its documentation and its own SDK name this field differently
    return token, end if type(end) is int else None, status


def _locked(hours):
    return (f"Webull has locked sign-ins for this account for 24 hours, because too many requests were not approved. Another "
            f"try would start the 24 hours again, so Bullward asks nothing for another {hours} h.")
