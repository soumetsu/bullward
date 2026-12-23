"""Prompt 87 AC-12: a voice relay denied by the account guard closes once with 4403 and never reaches Gemini."""

import asyncio
import json
from unittest.mock import patch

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
    socket = FakeSocket({"profile_id": "protected-profile", "book": None})

    def deny(*_args, **_kwargs):
        raise auth.AuthError(401, "Sign in to change this account.")

    with patch.object(auth, "require_profile_write", deny), \
            patch.object(gemini_voice, "connect", side_effect=AssertionError("contacted Gemini")):
        asyncio.run(gemini_voice.relay(socket, tmp_path / "db.sqlite3"))
    assert socket.closes == [4403]
