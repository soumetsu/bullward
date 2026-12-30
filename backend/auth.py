"""Rudimentary local accounts, sessions and onboarding preferences.

This deliberately stays independent of external identity providers. It is a
single-machine bridge that can later be replaced by a server-side auth service.
"""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator

from .paper import transaction
from .workspace import PortfolioSettings, _add_portfolio


COOKIE_NAME = "bullward_session"
SESSION_DAYS = 14
PREFERENCES_VERSION = 1
LOGIN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@-]{2,127}$")
TICKER_PATTERN = re.compile(r"^[A-Z][A-Z0-9.-]{0,15}$")
_failures: dict[tuple[str, str], list[float]] = {}
_failure_lock = Lock()
_DUMMY_SALT = secrets.token_bytes(16)
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 60


class AuthError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def now() -> datetime:
    return datetime.now(UTC)


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def normalize_login(value: str) -> str:
    login = value.strip().lower()
    if not LOGIN_PATTERN.fullmatch(login):
        raise ValueError("Use a username or email with 3 to 128 letters, numbers, dots, dashes or @.")
    return login


def validate_password(value: str) -> str:
    if len(value) < 10:
        raise ValueError("Password must be at least 10 characters.")
    if len(value) > 256:
        raise ValueError("Password is too long.")
    groups = sum(bool(re.search(pattern, value)) for pattern in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if groups < 3:
        raise ValueError("Use at least three of: lowercase, uppercase, number and symbol.")
    return value


class SignUp(BaseModel):
    display_name: str = Field(min_length=1, max_length=48)
    login: str
    password: str
    profile_id: UUID | None = None

    @field_validator("display_name")
    @classmethod
    def clean_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Enter a display name.")
        return value

    @field_validator("login")
    @classmethod
    def clean_login(cls, value):
        return normalize_login(value)

    @field_validator("password")
    @classmethod
    def strong_password(cls, value):
        return validate_password(value)


class SignIn(BaseModel):
    login: str = Field(max_length=128)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("login")
    @classmethod
    def clean_login(cls, value):
        # Sign-in does not re-validate the sign-up format: a wrong login gets the same 401 as a wrong password.
        login = value.strip().lower()
        if not login:
            raise ValueError("Enter your username or email.")
        return login


class Preferences(BaseModel):
    version: Literal[1] = PREFERENCES_VERSION
    completed: bool = False
    goals: list[Literal["active_trading", "growth", "income", "capital_preservation", "learning"]] = Field(default_factory=list, max_length=5)
    horizons: list[Literal["scalp", "intraday", "swing", "long_term"]] = Field(default_factory=list, max_length=4)
    default_horizon: Literal["scalp", "intraday", "swing", "long_term"] = "intraday"
    experience: dict[Literal["stocks", "options", "algorithmic"], Literal["none", "beginner", "intermediate", "advanced"]] = Field(default_factory=dict)
    brokerages: list[Literal["webull", "schwab", "other", "none"]] = Field(default_factory=list, max_length=4)
    link_timing: Literal["later", "not_now"] = "later"
    risk_tolerance: Literal["conservative", "balanced", "aggressive"] = "balanced"
    default_risk_percent: float = Field(default=1.0, ge=0.1, le=5.0)
    instruments: list[Literal["stocks", "etfs", "options"]] = Field(default_factory=list, max_length=3)
    preferred_tickers: list[str] = Field(default_factory=list, max_length=20)
    seed_watchlist: bool = False
    dashboard_markets: bool = False
    ai_assistance: Literal["off", "suggestions", "automation_advice"] = "suggestions"

    @field_validator("preferred_tickers")
    @classmethod
    def clean_tickers(cls, values):
        result = []
        for raw in values:
            ticker = raw.strip().upper()
            if not TICKER_PATTERN.fullmatch(ticker):
                raise ValueError(f"Invalid ticker: {raw[:20]}")
            if ticker not in result:
                result.append(ticker)
        return result

    @field_validator("default_horizon")
    @classmethod
    def default_is_selected(cls, value, info):
        horizons = info.data.get("horizons") or []
        if horizons and value not in horizons:
            raise ValueError("Default horizon must be one of the selected horizons.")
        return value


def _password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _account_row(connection, profile_id: str):
    return connection.execute(
        """SELECT p.id, p.name, p.avatar, p.bio, c.login, c.created_at, c.last_login_at
           FROM workstation_profiles p JOIN profile_credentials c ON c.profile_id=p.id
           WHERE p.id=?""",
        (profile_id,),
    ).fetchone()


def create_account(db_path, request: SignUp):
    salt = secrets.token_bytes(16)
    digest = _password_digest(request.password, salt)
    created = stamp(now())
    with transaction(db_path) as connection:
        if connection.execute("SELECT 1 FROM profile_credentials WHERE login=? COLLATE NOCASE", (request.login,)).fetchone():
            raise AuthError(409, "That username or email is already in use.")
        if request.profile_id:
            profile_id = str(request.profile_id)
            profile = connection.execute("SELECT * FROM workstation_profiles WHERE id=?", (profile_id,)).fetchone()
            if profile is None:
                raise AuthError(404, "The local profile to claim was not found.")
            if connection.execute("SELECT 1 FROM profile_credentials WHERE profile_id=?", (profile_id,)).fetchone():
                raise AuthError(409, "This local profile already has a password. Sign in instead.")
            connection.execute("UPDATE workstation_profiles SET name=? WHERE id=?", (request.display_name, profile_id))
        else:
            profile_id = str(uuid4())
            connection.execute(
                "INSERT INTO workstation_profiles VALUES (?, ?, '👤', '')",
                (profile_id, request.display_name),
            )
            _add_portfolio(connection, profile_id, PortfolioSettings(name="Default"), str(uuid4()))
        connection.execute(
            """INSERT INTO profile_credentials
               (profile_id, login, password_salt, password_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (profile_id, request.login, salt, digest, created, created),
        )
        return dict(_account_row(connection, profile_id))


def _prune_failures(key, monotonic_seconds):
    cutoff = monotonic_seconds - FAILURE_WINDOW_SECONDS
    recent = [value for value in _failures.get(key, []) if value >= cutoff]
    if recent:
        _failures[key] = recent
    else:
        _failures.pop(key, None)
    return recent


def sign_in(db_path, request: SignIn, client_key: str, monotonic_seconds: float):
    failure_key = (client_key, request.login)
    with _failure_lock:
        if len(_prune_failures(failure_key, monotonic_seconds)) >= MAX_FAILURES:
            raise AuthError(429, "Too many sign-in attempts. Wait one minute and try again.")
    # The scrypt check (tens of ms of CPU) runs on a read-only connection, outside the BEGIN IMMEDIATE write lock,
    # so sign-in never stalls engine or order writes. Unknown logins hash a dummy salt for similar timing.
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        credential = reader.execute(
            "SELECT * FROM profile_credentials WHERE login=? COLLATE NOCASE", (request.login,)
        ).fetchone()
    salt = bytes(credential["password_salt"]) if credential is not None else _DUMMY_SALT
    digest = _password_digest(request.password, salt)
    valid = credential is not None and hmac.compare_digest(bytes(credential["password_hash"]), digest)
    if not valid:
        with _failure_lock:
            recent = _prune_failures(failure_key, monotonic_seconds)
            recent.append(monotonic_seconds)
            _failures[failure_key] = recent
        raise AuthError(401, "Username/email or password is incorrect.")
    with _failure_lock:
        _failures.pop(failure_key, None)
    with transaction(db_path) as connection:
        signed_in = stamp(now())
        connection.execute(
            "UPDATE profile_credentials SET last_login_at=?, updated_at=updated_at WHERE profile_id=?",
            (signed_in, credential["profile_id"]),
        )
        return dict(_account_row(connection, credential["profile_id"]))


def create_session(db_path, profile_id: str, *, lifetime: timedelta = timedelta(days=SESSION_DAYS)):
    token = secrets.token_urlsafe(32)
    created = now()
    expires = created + lifetime
    with transaction(db_path) as connection:
        # Indexed by (profile_id, expires_at): drops this account's expired or revoked sessions, never a table scan.
        connection.execute(
            "DELETE FROM auth_sessions WHERE profile_id=? AND (expires_at<=? OR revoked_at IS NOT NULL)",
            (profile_id, stamp(created)),
        )
        connection.execute(
            "INSERT INTO auth_sessions VALUES (?, ?, ?, ?, NULL)",
            (_token_digest(token), profile_id, stamp(created), stamp(expires)),
        )
    return token, expires


def account_for_token(db_path, token: str | None, *, at: datetime | None = None):
    if not token:
        return None
    moment = stamp(at or now())
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """SELECT s.profile_id FROM auth_sessions s
               WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at>?""",
            (_token_digest(token), moment),
        ).fetchone()
        account = _account_row(connection, row["profile_id"]) if row else None
        return dict(account) if account else None  # a session whose profile has no credentials is no account


def sign_out(db_path, token: str | None):
    if not token:
        return
    with transaction(db_path) as connection:
        connection.execute(
            "UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
            (stamp(now()), _token_digest(token)),
        )


def profile_has_credentials(db_path, profile_id: str) -> bool:
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute("SELECT 1 FROM profile_credentials WHERE profile_id=?", (profile_id,)).fetchone() is not None


def require_profile_write(db_path, profile_id: str, token: str | None):
    if not profile_has_credentials(db_path, profile_id):
        return None  # Compatibility: legacy passwordless profiles stay usable locally.
    account = account_for_token(db_path, token)
    if account is None:
        raise AuthError(401, "Sign in to change this account.")
    if account["id"] != profile_id:
        raise AuthError(403, "Switch to this account before changing it.")
    return account


def require_live_session(db_path, token: str | None, profile_id: str | None = None):
    """LIVE (Prompt 87): every live read and write needs a signed-in session on a password-protected profile. Unlike
    require_profile_write, a passwordless profile never passes, so nothing on the network reaches live accounts
    without the owner's password."""
    account = account_for_token(db_path, token)
    if account is None or not profile_has_credentials(db_path, account["id"]):
        raise AuthError(401, "Sign in with a password-protected account to use LIVE.")
    if profile_id is not None and account["id"] != str(profile_id):
        raise AuthError(403, "Switch to this account before using its LIVE accounts.")
    return account


def require_book_write(db_path, book: str, token: str | None):
    """Authorize a write addressed by portfolio id (orders, automation) through its owning profile."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT profile_id FROM paper_portfolios WHERE id=?", (str(book),)).fetchone()
    if row is None:
        return None  # Unknown books keep their existing 404/409 handling downstream.
    return require_profile_write(db_path, row[0], token)


def require_run_write(db_path, run_id: str, token: str | None):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT book FROM paper_automation_runs WHERE id=?", (str(run_id),)).fetchone()
    return require_book_write(db_path, row[0], token) if row else None


def require_ma_account_write(db_path, account_id: str, token: str | None):
    """Authorize a write or private read on a multi-asset paper account through its owning profile."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ma_accounts'").fetchone():
            return None
        row = connection.execute("SELECT profile_id FROM ma_accounts WHERE id=?", (str(account_id),)).fetchone()
    if row is None:
        return None
    return require_profile_write(db_path, row[0], token)


def require_ma_run_write(db_path, run_id: str, token: str | None):
    """Authorize a write or private read on a multi-asset automation run through its owning account."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ma_automation_runs'").fetchone():
            return None
        row = connection.execute("SELECT account_id FROM ma_automation_runs WHERE id=?", (str(run_id),)).fetchone()
    return require_ma_account_write(db_path, row[0], token) if row else None


def require_sim_experiment_write(db_path, experiment_id: str, token: str | None):
    """Authorize a write or private read on a Causal Automation Lab experiment through its owning profile."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sim_experiments'").fetchone():
            return None
        row = connection.execute("SELECT profile_id FROM sim_experiments WHERE id=?", (str(experiment_id),)).fetchone()
    if row is None:
        return None
    return require_profile_write(db_path, row[0], token)


def _snapshot_origin(connection, snapshot_id):
    """(book, replay) frozen into a snapshot: its portfolio id and whether it was taken in a Replay session."""
    row = connection.execute("SELECT json_extract(snapshot_json, '$.facts.account.book'), "
                             "json_extract(snapshot_json, '$.replay') IS NOT NULL FROM decision_snapshots WHERE id=?",
                             (str(snapshot_id),)).fetchone()
    return (row[0], bool(row[1])) if row else (None, False)


LEGACY_LEDGERS = frozenset({"live"})   # the built-in paper ledger id (a paper book, not a real-money account)


def _require_saved_book(db_path, book, token, *, replay=False):
    """Saved snapshots, decisions and captures keep their portfolio's ownership. A portfolio row decides it, and the
    built-in ledger keeps today's behaviour. A Replay snapshot on a Replay ledger also keeps today's behaviour until
    the Milestone C account registry gives ledgers an owner (AC-3). Anything else was taken from a portfolio that has
    since been deleted, so its owner can no longer be proven: fail closed rather than expose its private facts. A
    portfolio can never take a Replay cursor, so a ledger later created under a deleted portfolio's id cannot reopen
    that portfolio's snapshots (Prompt 87, AC-2 and AC2-1)."""
    if not book:
        return None   # bookless records hold no account facts
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        owner = connection.execute("SELECT profile_id FROM paper_portfolios WHERE id=?", (str(book),)).fetchone()
        ledger = owner is None and replay and connection.execute("SELECT 1 FROM paper_accounts WHERE id=?",
                                                                 (str(book),)).fetchone() is not None
    if owner is not None:
        return require_profile_write(db_path, owner[0], token)
    if ledger or str(book) in LEGACY_LEDGERS:
        return None
    raise AuthError(404, "This saved record belonged to a portfolio that was deleted, so it is no longer available.")


def require_snapshot_access(db_path, snapshot_id, token: str | None):
    """Authorize a decision snapshot read or use through the portfolio frozen into it (stored ownership)."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        book, replay = _snapshot_origin(connection, snapshot_id)
    return _require_saved_book(db_path, book, token, replay=replay)


def require_decision_access(db_path, decision_id, token: str | None):
    """Authorize a decision, its capture, voice summary or chat through the snapshot it was made from."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT json_extract(decision_json, '$.snapshot_id') FROM decisions WHERE id=?",
                                 (str(decision_id),)).fetchone()
        book, replay = _snapshot_origin(connection, row[0]) if row and row[0] else (None, False)
    return _require_saved_book(db_path, book, token, replay=replay)


def load_preferences(db_path, profile_id: str):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT preferences_json, updated_at FROM account_preferences WHERE profile_id=?", (profile_id,)
        ).fetchone()
    defaults = Preferences().model_dump()
    if row is None:
        return {**defaults, "updated_at": None}
    # Older saved versions gain any fields added later with their defaults.
    return {**defaults, **json.loads(row[0]), "updated_at": row[1]}


def save_preferences(db_path, profile_id: str, preferences: Preferences):
    payload = preferences.model_dump()
    updated = stamp(now())
    with transaction(db_path) as connection:
        if not connection.execute("SELECT 1 FROM workstation_profiles WHERE id=?", (profile_id,)).fetchone():
            raise AuthError(404, "Account not found.")
        connection.execute(
            """INSERT INTO account_preferences VALUES (?, ?, ?, ?)
               ON CONFLICT(profile_id) DO UPDATE SET version=excluded.version,
               preferences_json=excluded.preferences_json, updated_at=excluded.updated_at""",
            (profile_id, preferences.version, json.dumps(payload, separators=(",", ":")), updated),
        )
        if preferences.seed_watchlist and preferences.preferred_tickers:
            items = json.dumps([{"symbol": ticker} for ticker in preferences.preferred_tickers])
            existing = connection.execute(
                "SELECT id FROM watchlists WHERE owner=? AND name='Getting started'", (profile_id,)
            ).fetchone()
            if existing:
                connection.execute("UPDATE watchlists SET items=? WHERE id=?", (items, existing[0]))
            else:
                connection.execute(
                    "INSERT INTO watchlists VALUES (?, ?, 'Getting started', NULL, ?)",
                    (str(uuid4()), profile_id, items),
                )
    return {**payload, "updated_at": updated}


# TODO(server-auth): replace this local credential/session store with a TLS-only
# identity service, add verified email and password reset, rotate signing/session
# keys centrally, and enforce authorization on every portfolio-scoped endpoint.
