"""Explicit Webull phone verification. Never print credentials or response bodies."""

from datetime import UTC, datetime
from http.client import HTTPSConnection, HTTPException
import json
import os
import re
import tempfile
import time
from uuid import uuid4

from backend.settings import ENV_FILE, setting
from backend.webull import HOST, signed_headers


def token_request(token=None):
    key, secret = setting("WEBULL_API_KEY"), setting("WEBULL_API_SECRET")
    if not key or not secret:
        raise SystemExit("Configure WEBULL_API_KEY and WEBULL_API_SECRET first.")
    path = "/auth/tokens/check" if token else "/auth/tokens/create"
    body = json.dumps({"token": token} if token else {}, separators=(",", ":")).encode()
    headers = signed_headers(path, {}, key, secret, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             uuid4().hex, body)
    headers["Content-Type"] = "application/json"
    connection = HTTPSConnection(HOST, timeout=12)
    try:
        connection.request("POST", path, body, headers)
        response = connection.getresponse()
        if response.status != 200:
            raise SystemExit(f"Webull verification request failed (HTTP {response.status}).")
        data = json.loads(response.read(65536))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, HTTPException, ValueError):
        raise SystemExit("Unable to read Webull verification status.") from None
    finally:
        connection.close()


def save_token(token, path=ENV_FILE):
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token) or token[0] in "'\"":
        raise SystemExit("Webull returned an unusable token.")
    original = path.read_bytes() if path.exists() else b""
    lines = original.decode("utf-8-sig").splitlines(keepends=True)
    kept = [line for line in lines if not re.match(r"^\s*(?:export\s+)?WEBULL_ACCESS_TOKEN\s*=", line)]
    text = "".join(kept)
    newline = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith("\n"):
        text += newline
    text += "WEBULL_ACCESS_TOKEN=" + token + newline
    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".env.", delete=False) as temp:
        temp.write(text.encode(encoding))
    try:
        os.replace(temp.name, path)
    finally:
        if os.path.exists(temp.name):
            os.unlink(temp.name)


def main():
    data = token_request()
    token = data.get("token")
    if not token:
        raise SystemExit("Webull did not issue a token.")
    deadline = time.monotonic() + 300
    print("Check Webull > Menu > Messages > OpenAPI Notifications. Approve only your request.", flush=True)
    while data.get("status") == "PENDING" and time.monotonic() < deadline:
        time.sleep(5)
        data = token_request(token)
    if data.get("status") != "NORMAL":
        raise SystemExit("Verification was not completed. Local credentials are unchanged.")
    save_token(data.get("token") or token)
    print("Webull verified the token. Saved locally in .env.")


if __name__ == "__main__":
    main()
