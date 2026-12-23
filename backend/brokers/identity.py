"""Stand-ins for raw broker account identifiers.

Account numbers, Schwab hash values and Webull account ids are never written to disk. They are read from the broker when
needed and kept in this process's memory. Everything else in the app sees a fingerprint (HMAC-SHA256 of
``provider:raw id``) and a mask such as ``••1234``. Only the random fingerprint key is stored, in the git-ignored 0600
file ``backend/data/broker-fingerprint.key``: it is created once, and losing it changes every fingerprint.
"""

from __future__ import annotations

from hashlib import sha256
import hmac
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading

from .. import settings
from . import redaction

KEY_FILE = "backend/data/broker-fingerprint.key"


class IdentityError(RuntimeError):
    """The fingerprint key cannot be read or created."""


def mask(number) -> str:
    number = str(number or "")
    return "••" + (number[-4:] if len(number) >= 6 else "••")


class Identities:
    def __init__(self, path: Path | None = None):
        self._path = path
        self._lock = threading.RLock()
        self._key: bytes | None = None
        self._accounts: dict[str, dict[str, dict]] = {}     # provider -> fingerprint -> {"id", "number", "hash"}

    def __repr__(self) -> str:
        return "<Identities>"

    @property
    def path(self) -> Path:
        return self._path or settings.ENV_FILE.parent / KEY_FILE

    def _read_key(self) -> bytes:
        with self._lock:
            if self._key is None:
                try:
                    if not self.path.exists():
                        self._create_key()
                    text = self.path.read_text(encoding="ascii").strip()
                    if not re.fullmatch(r"[0-9a-f]{64}", text):
                        # Never replaced by a new key: every saved fingerprint would stop matching its account.
                        raise IdentityError("The local broker fingerprint key is damaged. Restore it.")
                    if self.path.stat().st_mode & 0o077:
                        os.chmod(self.path, 0o600)
                except (OSError, UnicodeError):
                    raise IdentityError("The local broker fingerprint key could not be read or created.") from None
                self._key = bytes.fromhex(text)
            return self._key

    def _create_key(self) -> None:
        """A complete 0600 file appears under the final name, or nothing does; a key that is already there wins."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)    # mode 0600
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(secrets.token_hex(32))
                handle.flush()
                os.fsync(handle.fileno())
            os.link(temp, self.path)
        except FileExistsError:
            pass
        finally:
            os.unlink(temp)

    def _digest(self, value: str) -> str:
        return hmac.new(self._read_key(), value.encode(), sha256).hexdigest()

    def remember(self, provider: str, entries: list[dict]) -> list[str]:
        """Replace this provider's accounts, in memory, with ``{"id", "number", "hash"}`` entries and return their
        fingerprints. ``id`` identifies the account for good; ``hash`` is Schwab's path value, which may change."""
        redaction.register(*(entry.get(name) for entry in entries for name in ("id", "number", "hash")))
        fingerprints = [self._digest(f"{provider}:{entry['id']}") for entry in entries]
        with self._lock:
            self._accounts[provider] = dict(zip(fingerprints, entries))
        return fingerprints

    def resolve(self, provider: str, fingerprint: str) -> dict | None:
        """The raw identifiers, for building a request to that broker only. None when not (or no longer) known."""
        with self._lock:
            entry = self._accounts.get(provider, {}).get(fingerprint)
            return dict(entry) if entry else None

    def provider_of(self, fingerprint: str) -> str | None:
        with self._lock:
            return next((provider for provider, known in self._accounts.items() if fingerprint in known), None)

    def order_ref(self, provider: str, order_id: str | None) -> str | None:
        """A stable stand-in for a broker order id, which is registered for redaction and not kept here."""
        if not order_id:
            return None
        redaction.register(order_id, orders=True)
        return self._digest(f"{provider}:order:{order_id}")

    def forget(self, provider: str) -> bool:
        """Clear this provider's accounts from memory. Broker logins (Schwab's OAuth token) are not touched."""
        with self._lock:
            return self._accounts.pop(provider, None) is not None
