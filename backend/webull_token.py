"""Checkout-local Webull SDK token storage with no network behavior."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile


ROOT = Path(__file__).resolve().parents[1]
TOKEN_DIR = ROOT / ".bullward-local" / "webull-openapi"
TOKEN_FILE = TOKEN_DIR / "token.txt"


def configure_sdk_token_dir() -> Path:
    """Pin the vendor SDK to this checkout even when the caller changed cwd."""
    os.environ["WEBULL_OPENAPI_TOKEN_DIR"] = str(TOKEN_DIR)
    return TOKEN_DIR


def load_verified_sdk_token(path: Path = TOKEN_FILE) -> str | None:
    """Read only a previously phone-verified SDK token; never creates/checks one."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 3 or not lines[0].strip() or lines[2].strip() != "NORMAL":
        return None
    return lines[0].strip()


def save_verified_sdk_token(token: str, expires: object, path: Path = TOKEN_FILE) -> None:
    """Atomically store the three-line format expected by Webull's TokenManager."""
    if not token or "\n" in token or "\r" in token:
        raise ValueError("invalid Webull token")
    expiry = str(expires)
    if not expiry.isdigit():
        raise ValueError("invalid Webull token expiry")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix="token.", delete=False) as temp:
        temp.write(f"{token}\n{expiry}\nNORMAL\n")
        temp_path = Path(temp.name)
    try:
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
