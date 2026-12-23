"""Prompt 87 AC-12: a voice relay denied by the account guard closes once with 4403 and never reaches Gemini."""

import asyncio
import json
from unittest.mock import patch

import pytest

from backend import auth, gemini_voice


class FakeSocket:
    def __init__(self, context):
        self.context, self.closes, self.cookies = context, [], {}

    async def accept(self):
        pass

    async def receive_text(self):
        return json.dumps(self.context)

    async def close(self, code, reason=""):
        self.closes.append(code)


def test_denied_relay_closes_once_and_never_connects(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    socket = FakeSocket({"profile_id": "00000000-0000-4000-8000-000000000009", "book": None})

    def deny(*_args, **_kwargs):
        raise auth.AuthError(401, "Sign in to change this account.")

    with patch.object(auth, "require_profile_write", deny), \
            patch.object(gemini_voice, "connect", side_effect=AssertionError("contacted Gemini")):
        asyncio.run(gemini_voice.relay(socket, tmp_path / "db.sqlite3"))
    assert socket.closes == [4403]


@pytest.mark.parametrize("context", [
    {"book": "lv_" + "a" * 32}, {"book": "nonsense"}, {"book": ["live"]}, {"book": 5},
    {"profile_id": "live"}, {"profile_id": "lv_" + "a" * 32}, {"profile_id": {"id": 1}, "book": "live"}])
def test_ids_that_are_not_paper_are_refused_before_any_check(monkeypatch, tmp_path, context):
    """Prompt 87 C-be F4: a LIVE account id is refused here as on every other paper route."""
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    socket = FakeSocket(context)
    with patch.object(auth, "require_profile_write", side_effect=AssertionError("checked")), \
            patch.object(auth, "require_book_write", side_effect=AssertionError("checked")), \
            patch.object(gemini_voice, "connect", side_effect=AssertionError("contacted Gemini")):
        asyncio.run(gemini_voice.relay(socket, tmp_path / "db.sqlite3"))
    assert socket.closes == [4400]


@pytest.mark.parametrize("book", ["live", "00000000-0000-4000-8000-000000000009", None, ""])
def test_paper_ids_still_reach_the_account_check_and_gemini(monkeypatch, tmp_path, book):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    seen = []
    with patch.object(auth, "require_book_write", lambda _db, name, _token: seen.append(name)), \
            patch.object(gemini_voice, "connect", side_effect=lambda *_args, **_options: seen.append("connect")):
        asyncio.run(gemini_voice.relay(FakeSocket({"book": book}), tmp_path / "db.sqlite3"))
    assert seen == ([book] if book else []) + ["connect"]
