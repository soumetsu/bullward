"""Rejected logins, kept over a restart so that a restart is not a fresh set of attempts with the same bad login.

One git-ignored 0600 file beside the fingerprint key. It holds, for each provider, a digest of the rejected login, how
often it was rejected in a row, the fingerprints of the accounts concerned and when it may be tried again. No credential
and no account identifier is in it.

The file exists only while a rejection counts. So a missing file means there is none, but a file that cannot be read or
is not exactly what ``save`` writes means there was one that is no longer known: ``load`` raises ``Damaged``.
"""

from __future__ import annotations

from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile

log = logging.getLogger("bullward.brokers")

FILE_NAME = "broker-rejections.json"
FIELDS = {"login", "count", "scope", "at", "until"}
EARLIEST = datetime(2020, 1, 1, tzinfo=UTC).timestamp()
AHEAD = 86400.0     # no wait with an end is longer than an hour; the rest allows for a corrected clock


class Damaged(Exception):
    """The file is there, but what it said is lost."""


@dataclass(frozen=True)
class Record:
    login: str                  # digest of the credentials
    count: int
    scope: frozenset[str]       # fingerprints
    at: float                   # epoch seconds
    until: float                # epoch seconds, or inf: not before the login changes


def load(path: Path, providers: Collection[str], now: float) -> dict[str, Record]:
    """What was saved, for these providers. Everything in the file must be valid, or nothing of it is believed."""
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise Damaged(f"it cannot be read ({type(error).__name__})") from None
    with suppress(OSError):
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        raise Damaged("it is not JSON") from None
    if not isinstance(data, dict) or not data:
        raise Damaged("it has no entries")
    if not data.keys() <= set(providers):
        raise Damaged("it names an unknown provider")
    return {provider: _record(entry, now) for provider, entry in data.items()}


def _record(entry, now: float) -> Record:
    if not isinstance(entry, dict) or entry.keys() != FIELDS:
        raise Damaged("an entry does not have the expected fields")
    if not _digest(entry["login"]):
        raise Damaged("a login digest is invalid")
    if type(entry["count"]) is not int or entry["count"] < 1:
        raise Damaged("a count is invalid")
    if not isinstance(entry["scope"], list) or not all(map(_digest, entry["scope"])):
        raise Damaged("a list of accounts is invalid")
    if not _time(entry["at"], now) or not (entry["until"] is None or _time(entry["until"], now)):
        raise Damaged("a time is invalid")
    if entry["until"] is not None and entry["until"] < entry["at"]:
        raise Damaged("a wait ends before it began")
    return Record(entry["login"], entry["count"], frozenset(entry["scope"]), float(entry["at"]),
                  math.inf if entry["until"] is None else float(entry["until"]))


def _digest(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _time(value, now: float) -> bool:
    return type(value) in (int, float) and EARLIEST <= value <= now + AHEAD      # false for NaN and both infinities


def save(path: Path, records: dict[str, Record]) -> None:
    """Replace the file as a whole, or remove it when nothing is left. A crash or power loss leaves the old file or the
    new one, never a part of it. A failure is logged and does not stop the read: the count is then only in memory."""
    temp = None
    try:
        if not records:
            try:
                path.unlink()
            except FileNotFoundError:
                return
            _sync_directory(path.parent)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)     # mode 0600
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({provider: {"login": one.login, "count": one.count, "scope": sorted(one.scope), "at": one.at,
                                  "until": None if one.until == math.inf else one.until}
                       for provider, one in records.items()}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        temp = None
        _sync_directory(path.parent)
    except OSError as error:
        log.warning("The broker login rejections could not be saved (%s).", type(error).__name__)
    finally:
        if temp is not None:
            with suppress(OSError):
                os.unlink(temp)


def _sync_directory(path: Path) -> None:
    """Make the new name (or its removal) last. Only POSIX can open a directory for this."""
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
