"""The sign-in to Webull from the LIVE page: a token is asked for by a press, approved on the phone, saved for its profile.

Webull itself is mocked, at an address of its own: the test trap refuses these paths at the real one."""
import json
import logging
import os
import re
import stat
import time
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from backend import live_accounts, settings, webull_login
from backend.brokers import webull_live
from backend.tests.test_live_routes import brokers, client, clock, db, http, link, oauth, ok, other, sign_up  # noqa: F401
from scripts import verify_webull

URL = "/api/live/brokers/webull/sign-in"
TOKEN, KEY, SECRET = "0123456789abcdef0123456789abcdef", "live-key-fixture", "live-secret-fixture"
END = 1_800_000_000_000


@pytest.fixture
def webull(monkeypatch, tmp_path):
    """Webull's two token paths. ``status`` is what it says about the token; ``reply`` replaces the whole answer once."""
    seen, now, saved = [], [5000.0], tmp_path / "data" / "webull-live-token.json"
    for name, value in dict(READ_ENABLED="1", APP_KEY=KEY, APP_SECRET=SECRET, TOKEN_PATH=str(saved)).items():
        monkeypatch.setenv("WEBULL_LIVE_" + name, value)
    phone = SimpleNamespace(status="PENDING", reply=None, seen=seen, during=None, saved=saved,
                            read=lambda: json.loads(saved.read_text()) if saved.exists() else None,
                            paths=lambda: [request.url.path for request in seen])

    def answer(request):
        seen.append(request)
        if phone.during:
            hook, phone.during = phone.during, None
            hook()
        reply, phone.reply = phone.reply, None
        if isinstance(reply, Exception):
            raise reply
        return reply or httpx.Response(200, json={"token": TOKEN, "expires_at": END, "status": phone.status})

    def later(seconds):
        now[0] += seconds

    phone.later = later
    monkeypatch.setattr(webull_login, "ORIGIN", "https://webull.example.test")
    monkeypatch.setattr(webull_login, "_transport", httpx.MockTransport(answer))
    monkeypatch.setattr(webull_login.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(webull_login, "_open", None)
    monkeypatch.setattr(webull_login, "_locked_at", 0.0)
    return phone


def refused(code, reason, message="x"):
    return httpx.Response(code, json={"error_code": reason, "message": message})


def test_the_origin_is_webulls_production_host():
    assert webull_login.ORIGIN == "https://api.webull.com" and webull_login._transport is None


def test_a_press_an_approval_and_a_connection(http, brokers, webull):
    started = ok(http.post(URL))
    assert started == dict(state="waiting", message="", seconds_left=300, signed_in=False)
    assert webull.read() is None
    webull.later(5)
    assert ok(http.post(URL + "/check"))["seconds_left"] == 295
    webull.status = "NORMAL"
    webull.later(5)
    approved = http.post(URL + "/check")
    assert ok(approved) == dict(state="approved", message="", seconds_left=None, signed_in=True)
    assert webull.read() == dict(token=TOKEN, expires_at=END, status="NORMAL")
    assert stat.S_IMODE(webull.saved.stat().st_mode) == 0o600
    assert webull.paths() == ["/auth/tokens/create", "/auth/tokens/check", "/auth/tokens/check"]
    assert webull_live.credentials(0) == (KEY, SECRET, TOKEN)
    assert not brokers["webull"].listed             # signed in is not connected: that is the next step
    link(http, "webull")
    assert ok(http.post(URL + "/check"))["state"] == "none" and len(webull.seen) == 3


def test_the_requests_are_signed_posts_with_the_token_in_the_body(http, webull):
    ok(http.post(URL))
    webull.later(5)
    ok(http.post(URL + "/check"))
    create, check = webull.seen
    assert (create.method, create.content, json.loads(check.content)) == ("POST", b"{}", {"token": TOKEN})
    for request in webull.seen:
        assert request.headers["x-app-key"] == KEY and request.headers["x-signature"] and request.headers["content-type"] == "application/json"
        assert SECRET not in str(request.headers) and TOKEN not in str(request.url)


def test_nothing_of_the_login_reaches_the_page_or_the_log(http, webull, caplog):
    caplog.set_level(logging.DEBUG)
    answers = [http.post(URL)]
    webull.status = "NORMAL"
    webull.later(5)
    answers += [http.post(URL + "/check"), http.get("/api/live/accounts")]
    shown = "".join(answer.text for answer in answers) + caplog.text
    assert not any(secret in shown for secret in (TOKEN, KEY, SECRET))


def test_a_second_press_sends_no_second_request_to_the_phone(http, webull):
    ok(http.post(URL))
    webull.later(100)
    assert ok(http.post(URL))["seconds_left"] == 200 and webull.paths() == ["/auth/tokens/create"]


def test_a_press_while_webull_is_still_being_asked_starts_nothing(http, webull):
    inside = []
    webull.during = lambda: inside.append(webull_login._open.token)
    ok(http.post(URL))
    assert inside == [""]       # noted before the request, so another press finds it


def test_a_page_that_looks_while_webull_is_still_being_asked_waits(db, webull, monkeypatch):
    owner, session = sign_up(db, "third@example.test")
    monkeypatch.setattr(webull_login, "_open", webull_login.Attempt(owner, (KEY, SECRET), 4990.0))
    assert ok(client(session).post(URL + "/check"))["state"] == "waiting" and not webull.seen


def test_looking_at_the_page_asks_webull_nothing(http, webull):
    assert ok(http.post(URL + "/check")) == dict(state="none", message="", seconds_left=None, signed_in=False)
    ok(http.post(URL))
    for _ in range(3):
        ok(http.post(URL + "/check"))       # three pages at once
    webull.later(webull_login.ASK_SECONDS - 1)
    ok(http.post(URL + "/check"))
    assert webull.paths() == ["/auth/tokens/create", "/auth/tokens/check"]


def test_not_approved_in_time(http, webull):
    ok(http.post(URL))
    webull.later(301)
    ended = ok(http.post(URL + "/check"))
    assert ended["state"] == "ended" and "Sign in again" in ended["message"] and webull.read() is None
    assert ok(http.post(URL + "/check"))["state"] == "none"
    assert ok(http.post(URL))["seconds_left"] == 300


def test_an_approval_in_the_last_seconds_counts(http, webull):
    ok(http.post(URL))
    webull.status = "NORMAL"
    webull.later(310)
    assert ok(http.post(URL + "/check"))["state"] == "approved" and webull.read()


@pytest.mark.parametrize("status", ["INVALID", "EXPIRED", "SOMETHING"])
def test_a_declined_request_keeps_the_old_login(http, webull, status):
    webull.saved.parent.mkdir()
    webull.saved.write_text(json.dumps({"token": "old-token-fixture"}))
    ok(http.post(URL))
    webull.status = status
    webull.later(5)
    assert ok(http.post(URL + "/check"))["state"] == "ended"
    assert webull.read() == {"token": "old-token-fixture"}


def test_a_lost_answer_while_waiting_is_asked_again(http, webull):
    ok(http.post(URL))
    for reply in (httpx.ConnectTimeout("x"), httpx.Response(500), httpx.Response(429), httpx.Response(502, text="<html>")):
        webull.later(5)
        webull.reply = reply
        waiting = ok(http.post(URL + "/check"))
        assert waiting["state"] == "waiting" and "asks again" in waiting["message"]
    webull.status = "NORMAL"
    webull.later(5)
    assert ok(http.post(URL + "/check"))["state"] == "approved"


def test_no_answer_after_the_time_is_up_ends_the_sign_in(http, webull):
    ok(http.post(URL))
    webull.later(301)
    webull.reply = httpx.ConnectTimeout("x")
    assert http.post(URL + "/check").status_code == 502 and ok(http.post(URL + "/check"))["state"] == "none"


def test_a_refusal_while_waiting_ends_the_sign_in(http, webull):
    ok(http.post(URL))
    webull.later(5)
    webull.reply = refused(401, "UNAUTHORIZED")
    assert http.post(URL + "/check").status_code == 502
    assert ok(http.post(URL + "/check"))["state"] == "none"


@pytest.mark.parametrize("reply, says", [
    (refused(417, "NO_AVAILABLE_DEVICE"), "trusted phone"), (refused(401, "UNAUTHORIZED"), "WEBULL_LIVE_APP_KEY"),
    (refused(401, "UNAUTHORIZED", "Invalid credentials. Please verify your credentials and ensure you are connecting to the correct "
                                  "environment."), r"does not know this app key.*WEBULL_LIVE_APP_KEY"),
    (refused(401, "UNAUTHORIZED", "Header x-signature is invalid."), r"secret does not match.*WEBULL_LIVE_APP_SECRET.* Webull says: \"Header x-signature is invalid\.\"$"),
    (refused(401, "UNAUTHORIZED", "Header x-timestamp is invalid."), "clock is wrong"),
    (refused(417, "INVALID_PARAMETER"), "HTTP 417, INVALID_PARAMETER"), (refused(403, "secret stuff"), r"HTTP 403\)"),
    (httpx.Response(429), "in a minute"), (httpx.ReadTimeout("x"), "ignore it"), (httpx.Response(200, text="<html>"), "unreadable"),
    (httpx.Response(200, json=[1]), "unreadable"), (httpx.Response(200, json={"token": "a\nb" * 8, "status": "PENDING"}), "unreadable"),
    (httpx.Response(200, json={"token": TOKEN}), "unreadable"), (httpx.Response(200, json={"token": TOKEN, "status": "INVALID"}), "did not start"),
    (httpx.Response(200, json={"token": TOKEN, "status": "PENDING", "more": "x" * 70000}), "unreadable"), (httpx.Response(302, headers={"location": "https://x.test"}), "HTTP 302")])
def test_a_sign_in_that_does_not_start_says_why_and_leaves_nothing_open(http, webull, reply, says):
    webull.reply = reply
    answer = http.post(URL)
    assert answer.status_code == 502
    assert re.search(says, answer.json()["detail"]), answer.text
    assert webull_login._open is None and webull.read() is None and len(webull.seen) == 1
    ok(http.post(URL))


def test_webulls_lock_is_not_extended_also_not_after_a_restart(http, webull, monkeypatch, capsys):
    """Any token request during the 24 hours starts them again."""
    webull.reply = refused(417, "VERIFY_FAILURE_EXCEED_LIMIT")
    assert "24 hours" in http.post(URL).json()["detail"]
    lock = webull.saved.with_name("webull-live-token.json.lock")
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    monkeypatch.setattr(webull_login, "_locked_at", 0.0)        # the restart

    def age(hours):
        os.utime(lock, (time.time() - hours * 3600,) * 2)

    age(22.5)
    late = http.post(URL)
    assert late.status_code == 502 and "another 2 h" in late.text and len(webull.seen) == 1
    monkeypatch.setattr(verify_webull, "configure_sdk_token_dir", lambda: None)
    monkeypatch.setattr(verify_webull, "token_request", lambda *args: pytest.fail("Webull was asked"))
    with pytest.raises(SystemExit, match="wait 2 h"):
        verify_webull.main()
    age(24.01)
    ok(http.post(URL))


def test_the_lock_counts_when_its_file_cannot_be_written(http, webull, monkeypatch):
    monkeypatch.setattr(webull_login, "write_token_file", lambda *args: (_ for _ in ()).throw(OSError("full")))
    webull.reply = refused(417, "VERIFY_FAILURE_EXCEED_LIMIT")
    http.post(URL)
    assert "another 24 h" in http.post(URL).text and len(webull.seen) == 1


@pytest.mark.parametrize("path", [URL, URL + "/check"])
def test_the_lock_counts_when_the_sign_in_was_cancelled_meanwhile(http, webull, path):
    if path != URL:
        ok(http.post(URL))
        webull.later(5)
    webull.reply = refused(417, "VERIFY_FAILURE_EXCEED_LIMIT")
    webull.during = lambda: webull_login.cancel(webull_login._open.profile)
    assert ok(http.post(path))["state"] == "none"
    asked = len(webull.seen)
    assert "another 24 h" in http.post(URL).text and len(webull.seen) == asked


@pytest.mark.parametrize("step", ["disconnect", "release"])
def test_an_approval_after_a_disconnect_or_release_brings_nothing_back(http, other, brokers, webull, step):
    link(http, "webull")
    if step == "release":
        ok(http.post("/api/live/brokers/webull/disconnect"))
    ok(http.post(URL))
    ok(http.post(f"/api/live/brokers/webull/{step}", json={"confirm": True} if step == "release" else None))
    webull.status = "NORMAL"
    webull.later(5)
    assert ok(http.post(URL + "/check"))["state"] == "none" and webull.read() is None
    if step == "release":
        link(other, "webull")


def test_another_profile_does_not_end_a_sign_in(http, other, brokers, webull):
    ok(http.post(URL))
    webull_login.cancel("another-profile")
    assert ok(http.post(URL + "/check"))["state"] == "waiting"


@pytest.mark.parametrize("path", [URL, URL + "/check"])
def test_a_disconnect_while_webull_is_being_asked_counts(http, brokers, webull, path):
    account, = link(http, "webull")
    if path != URL:
        ok(http.post(URL))
        webull.later(5)
    webull.status = "NORMAL"
    webull.during = lambda: webull_login.cancel(webull_login._open.profile)
    assert ok(http.post(path))["state"] == "none" and webull.read() is None


def test_a_connection_that_changes_just_before_the_save_wins(http, brokers, webull, monkeypatch):
    """The disconnect holds the turn while the approval waits for it."""
    link(http, "webull")
    ok(http.post(URL))

    class Turn:
        async def __aenter__(self):
            live_accounts.login_changed("webull")

        async def __aexit__(self, *error):
            return False

    webull.status = "NORMAL"
    webull.later(5)
    monkeypatch.setitem(live_accounts.turns, "webull", Turn())
    assert http.post(URL + "/check").status_code == 409 and webull.read() is None


def test_a_token_that_needs_no_approval_is_saved_at_once(http, webull):
    webull.status = "NORMAL"
    assert ok(http.post(URL))["state"] == "approved" and webull.read()["token"] == TOKEN


@pytest.mark.parametrize("name", ["READ_ENABLED", "APP_KEY", "APP_SECRET"])
def test_without_every_setting_webull_is_not_asked(http, webull, monkeypatch, name):
    monkeypatch.setenv("WEBULL_LIVE_" + name, "")
    assert http.post(URL).status_code == 409 and not webull.seen


def test_webulls_own_words_are_shown_and_logged_without_the_key(http, webull, caplog):
    webull.reply = refused(403, "FORBIDDEN", f"No permission\nfor {KEY} and {SECRET}. " + "x " * 300)
    detail = http.post(URL).json()["detail"]
    assert 'HTTP 403, FORBIDDEN). Webull says: "No permission for [redacted] and [redacted]. x x' in detail and len(detail) < 300
    assert "No permission for [redacted]" in caplog.text
    assert not any(secret in detail + caplog.text for secret in (KEY, SECRET))


def test_the_key_of_the_paper_account_is_not_sent(http, webull, monkeypatch):
    monkeypatch.setenv("WEBULL_PAPER_API_KEY", KEY)
    answer = http.post(URL)
    assert answer.status_code == 409 and "paper account" in answer.text and not webull.seen and KEY not in answer.text


def test_only_a_signed_in_live_page_can_start_it(db, webull):
    for page in (client(), client(sign_up(db, "third@example.test")[1], {})):
        for path in (URL, URL + "/check"):
            assert page.post(path).status_code in (401, 403, 409)
    assert not webull.seen


def test_another_profile_neither_sees_nor_takes_the_sign_in(http, other, brokers, webull):
    ok(http.post(URL))
    webull.later(5)
    webull.status = "NORMAL"
    assert ok(other.post(URL + "/check"))["state"] == "none" and other.post(URL).status_code == 409
    assert webull.paths() == ["/auth/tokens/create"]
    ok(http.post(URL + "/check"))
    assert other.post("/api/live/brokers/webull/connect").status_code == 409        # it belongs to who approved it
    assert other.post(URL).status_code == 409 and len(webull.seen) == 2


@pytest.mark.parametrize("connected", [True, False])
def test_a_webull_taken_by_another_profile_meanwhile_is_not_replaced(http, other, brokers, webull, connected):
    ok(http.post(URL))
    link(other, "webull")
    if not connected:
        ok(other.post("/api/live/brokers/webull/disconnect"))       # it stays reserved until the other profile releases it
    webull.later(5)
    webull.status = "NORMAL"
    assert http.post(URL + "/check").status_code == 409
    assert webull.read() is None and ok(http.post(URL + "/check"))["state"] == "none"


def test_a_key_changed_meanwhile_does_not_get_the_token_of_the_old_one(http, webull, monkeypatch):
    ok(http.post(URL))
    monkeypatch.setenv("WEBULL_LIVE_APP_KEY", "another-key")
    webull.later(5)
    webull.status = "NORMAL"
    assert http.post(URL + "/check").status_code == 409 and webull.read() is None


def test_signing_in_again_keeps_the_connection_and_its_accounts(http, brokers, webull):
    account, = link(http, "webull")
    before = live_accounts.changes["webull"]
    ok(http.post(URL))
    assert live_accounts.changes["webull"] == before        # the old login serves until the new one is approved
    webull.status = "NORMAL"
    webull.later(5)
    ok(http.post(URL + "/check"))
    assert live_accounts.changes["webull"] == before + 1
    shown = ok(http.get("/api/live/accounts"))
    assert shown["providers"][1]["connected"] and shown["accounts"][0]["id"] == account["id"]
    assert ok(http.post("/api/live/brokers/webull/refresh"))["state"] == "connected"


@pytest.mark.parametrize("name, kept", [("expires_at", END), ("expires", END), ("other", None)])
def test_the_end_of_the_token(http, webull, name, kept):
    webull.reply = httpx.Response(200, json={"token": TOKEN, name: END, "status": "NORMAL"})
    ok(http.post(URL))
    assert webull.read()["expires_at"] == kept
    assert webull_live.signed_in(END / 1000 - 1) and webull_live.signed_in(END / 1000) is (kept is None)


def test_the_saved_login_is_not_in_the_env_file(http, webull):
    webull.status = "NORMAL"
    ok(http.post(URL))
    assert not settings.ENV_FILE.exists()
