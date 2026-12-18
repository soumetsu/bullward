"""Versioned SQLite schema migration for Bullward's local databases."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time


PRIMARY = "primary"
BARS = "bars"
SCHEMA_VERSION = 9
BUSY_TIMEOUT_MS = 30_000


OBSERVATION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS observations (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        ticker TEXT NOT NULL,
        source_time_ms INTEGER NOT NULL CHECK (source_time_ms > 0),
        received_at_utc TEXT NOT NULL,
        source_message_json TEXT NOT NULL CHECK (json_valid(source_message_json)),
        source_event_id TEXT,
        revision_of_id INTEGER REFERENCES observations(id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS observations_exact_message
       ON observations(source, coalesce(source_event_id, ''), source_message_json)""",
    """CREATE INDEX IF NOT EXISTS observations_receipt_order
       ON observations(source, ticker, received_at_utc, id)""",
    """CREATE INDEX IF NOT EXISTS observations_source_order
       ON observations(ticker, source_time_ms, id)""",
    """CREATE INDEX IF NOT EXISTS observations_event
       ON observations(source, ticker, source_event_id, id)
       WHERE source_event_id IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS webull_bars (
        symbol TEXT NOT NULL, minute TEXT NOT NULL, session TEXT NOT NULL,
        acquired TEXT NOT NULL, origin TEXT NOT NULL,
        open REAL, high REAL, low REAL, close REAL, volume INTEGER,
        PRIMARY KEY(symbol, minute, acquired)
    )""",
)

PRIMARY_SCHEMA = (
    *OBSERVATION_SCHEMA,
    """CREATE TABLE IF NOT EXISTS paper_accounts (
        id TEXT PRIMARY KEY, symbol TEXT NOT NULL, cash TEXT NOT NULL,
        shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0),
        cost_basis TEXT NOT NULL DEFAULT '0', realized TEXT NOT NULL DEFAULT '0',
        cursor_id INTEGER REFERENCES observations(id)
    )""",
    """CREATE TABLE IF NOT EXISTS paper_orders (
        id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES paper_accounts(id),
        request_id TEXT NOT NULL, symbol TEXT NOT NULL, action TEXT NOT NULL, side TEXT NOT NULL,
        requested_quantity TEXT, quantity INTEGER, submitted_at TEXT NOT NULL, after_id INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'filled', 'rejected')), reason TEXT,
        order_type TEXT NOT NULL DEFAULT 'market', trigger_price TEXT, cancelled_at TEXT, checked_id INTEGER,
        UNIQUE (account_id, request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS paper_fills (
        order_id INTEGER PRIMARY KEY REFERENCES paper_orders(id),
        observation_id INTEGER NOT NULL REFERENCES observations(id),
        price TEXT NOT NULL, executed_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS paper_pnl (
        id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES paper_accounts(id),
        symbol TEXT NOT NULL, event TEXT NOT NULL, event_key TEXT NOT NULL,
        event_time TEXT NOT NULL, price_time TEXT NOT NULL, price TEXT NOT NULL,
        cash TEXT NOT NULL, shares INTEGER NOT NULL, realized TEXT NOT NULL,
        unrealized TEXT NOT NULL, total TEXT NOT NULL,
        UNIQUE(account_id, event, event_key)
    )""",
    """CREATE TABLE IF NOT EXISTS paper_positions (
        account_id TEXT REFERENCES paper_accounts(id), symbol TEXT NOT NULL,
        shares INTEGER NOT NULL CHECK(shares >= 0), cost_basis TEXT NOT NULL,
        PRIMARY KEY(account_id, symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS workstation_profiles (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, avatar TEXT NOT NULL, bio TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS paper_portfolios (
        id TEXT PRIMARY KEY REFERENCES paper_accounts(id),
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
        name TEXT NOT NULL, symbol TEXT NOT NULL, starting_cash TEXT NOT NULL DEFAULT '1000'
    )""",
    """CREATE TABLE IF NOT EXISTS portfolio_contributions (
        portfolio_id TEXT NOT NULL REFERENCES paper_portfolios(id),
        request_id TEXT NOT NULL, amount TEXT NOT NULL, added_at TEXT NOT NULL,
        PRIMARY KEY (portfolio_id, request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS opening_positions (
        book TEXT REFERENCES paper_portfolios(id), symbol TEXT, shares INTEGER, basis TEXT,
        value TEXT, imported TEXT, PRIMARY KEY(book, symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS watchlists (
        id TEXT PRIMARY KEY, owner TEXT REFERENCES workstation_profiles(id), name TEXT,
        tag TEXT REFERENCES paper_portfolios(id), items TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS chart_indicators (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
        type TEXT NOT NULL, window INTEGER NOT NULL CHECK (window > 0)
    )""",
    """CREATE TABLE IF NOT EXISTS option_iv (
        code TEXT, t INTEGER, iv REAL, PRIMARY KEY(code, t)
    )""",
    """CREATE TABLE IF NOT EXISTS option_marks (
        code TEXT, day TEXT, seen TEXT, mark TEXT, PRIMARY KEY(code, day)
    )""",
    """CREATE TABLE IF NOT EXISTS sandbox_book (
        book TEXT PRIMARY KEY, fingerprint TEXT UNIQUE, snapshot TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS option_runs (run TEXT PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS contracts (
        book TEXT, code TEXT, qty INTEGER, basis TEXT, mark TEXT, seen TEXT,
        PRIMARY KEY(book, code)
    )""",
    """CREATE TABLE IF NOT EXISTS tickets (
        id TEXT PRIMARY KEY, book TEXT, code TEXT, side TEXT,
        qty INTEGER, price TEXT, status TEXT, submitted TEXT, job TEXT UNIQUE
    )""",
    """CREATE TRIGGER IF NOT EXISTS save_mark_INSERT AFTER INSERT ON contracts BEGIN
        INSERT INTO option_marks VALUES(new.code, date(new.seen, '-5 hours'), new.seen, new.mark)
        ON CONFLICT(code, day) DO UPDATE SET seen=excluded.seen, mark=excluded.mark
        WHERE excluded.seen > seen;
    END""",
    """CREATE TRIGGER IF NOT EXISTS save_mark_UPDATE AFTER UPDATE ON contracts BEGIN
        INSERT INTO option_marks VALUES(new.code, date(new.seen, '-5 hours'), new.seen, new.mark)
        ON CONFLICT(code, day) DO UPDATE SET seen=excluded.seen, mark=excluded.mark
        WHERE excluded.seen > seen;
    END""",
    """CREATE TABLE IF NOT EXISTS mixed_runs (run TEXT PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS run_symbols (
        run TEXT, ticker TEXT, mode TEXT, PRIMARY KEY(run, ticker)
    )""",
    """CREATE TABLE IF NOT EXISTS scanner_runs (id TEXT PRIMARY KEY)""",
    """CREATE TABLE IF NOT EXISTS scanner_log (
        job TEXT PRIMARY KEY, evidence TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS paper_automation_runs (
        id TEXT PRIMARY KEY, book TEXT NOT NULL REFERENCES paper_accounts(id),
        symbol TEXT NOT NULL, interval TEXT NOT NULL, strategy TEXT NOT NULL,
        short_window INTEGER NOT NULL, long_window INTEGER NOT NULL,
        started_at TEXT NOT NULL, replay_start TEXT, replay_ceiling INTEGER,
        enabled INTEGER NOT NULL DEFAULT 1, test_mode INTEGER NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_paper_run
       ON paper_automation_runs(book) WHERE enabled = 1""",
    """CREATE TABLE IF NOT EXISTS paper_automation_jobs (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES paper_automation_runs(id),
        book TEXT NOT NULL, symbol TEXT NOT NULL, interval TEXT NOT NULL, strategy TEXT NOT NULL,
        candle TEXT NOT NULL, cutoff TEXT NOT NULL, cursor INTEGER,
        snapshot_id TEXT, decision_id TEXT UNIQUE, order_id INTEGER UNIQUE REFERENCES paper_orders(id),
        status TEXT NOT NULL, reason TEXT,
        UNIQUE(book, strategy, symbol, interval, candle)
    )""",
    """CREATE TABLE IF NOT EXISTS decision_snapshots (
        id TEXT PRIMARY KEY, snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json))
    )""",
    """CREATE TABLE IF NOT EXISTS decisions (
        id TEXT PRIMARY KEY, decision_json TEXT NOT NULL CHECK (json_valid(decision_json))
    )""",
    """CREATE TABLE IF NOT EXISTS decision_captures (
        decision_id TEXT PRIMARY KEY REFERENCES decisions(id),
        snapshot_id TEXT NOT NULL REFERENCES decision_snapshots(id), png BLOB NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chart_chat_assessments (
        id INTEGER PRIMARY KEY, conversation_id TEXT NOT NULL, symbol TEXT NOT NULL,
        mode TEXT NOT NULL, market_source TEXT NOT NULL,
        decision_id TEXT NOT NULL UNIQUE REFERENCES decisions(id)
    )""",
    """CREATE INDEX IF NOT EXISTS chart_chat_assessment_scope
       ON chart_chat_assessments (conversation_id, symbol, mode, market_source, id)""",
    """CREATE TABLE IF NOT EXISTS paper_risk (
        book TEXT PRIMARY KEY,
        level TEXT NOT NULL CHECK(level IN ('conservative', 'balanced', 'aggressive'))
    )""",
)


def _columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _add_column(connection, table, name, declaration):
    if name not in _columns(connection, table):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def _migrate_bars_v1(connection):
    for statement in OBSERVATION_SCHEMA:
        connection.execute(statement)


def _migrate_primary_v1(connection):
    for statement in PRIMARY_SCHEMA:
        connection.execute(statement)
    for name, declaration in (
        ("order_type", "TEXT NOT NULL DEFAULT 'market'"),
        ("trigger_price", "TEXT"),
        ("cancelled_at", "TEXT"),
        ("checked_id", "INTEGER"),
    ):
        _add_column(connection, "paper_orders", name, declaration)
    _add_column(connection, "paper_portfolios", "starting_cash", "TEXT NOT NULL DEFAULT '1000'")
    connection.execute(
        "INSERT OR IGNORE INTO option_marks SELECT code, date(seen, '-5 hours'), seen, mark FROM contracts"
    )
    connection.execute(
        "INSERT OR IGNORE INTO workstation_profiles VALUES (?, ?, ?, ?)",
        ("00000000-0000-4000-8000-000000000001", "Default", "●", ""),
    )
    connection.execute(
        "INSERT OR IGNORE INTO paper_accounts (id, symbol, cash) VALUES ('live', 'AAPL', '1000')"
    )
    connection.execute(
        """INSERT OR IGNORE INTO paper_portfolios (id, profile_id, name, symbol, starting_cash)
           VALUES ('live', '00000000-0000-4000-8000-000000000001', 'Default', '◆', '1000')"""
    )


# Version 2: server-side automation settings, latest strategy signal per symbol and
# Tier 1 managed positions (exit plan, high-water mark, exit routing state).
AUTOMATION_V2_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS automation_run_settings (
        run TEXT PRIMARY KEY REFERENCES paper_automation_runs(id),
        strategy TEXT NOT NULL, ignore_news INTEGER NOT NULL DEFAULT 1,
        supervisor INTEGER NOT NULL DEFAULT 0, allow_0dte INTEGER NOT NULL DEFAULT 0,
        risk_overrides TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(risk_overrides))
    )""",
    """CREATE TABLE IF NOT EXISTS automation_signals (
        run TEXT NOT NULL REFERENCES paper_automation_runs(id), symbol TEXT NOT NULL,
        candle TEXT NOT NULL, signal INTEGER NOT NULL,
        signal_json TEXT NOT NULL CHECK (json_valid(signal_json)),
        PRIMARY KEY (run, symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS automation_positions (
        id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES paper_automation_runs(id),
        book TEXT NOT NULL, symbol TEXT NOT NULL, code TEXT NOT NULL,
        instrument TEXT NOT NULL CHECK (instrument IN ('stock', 'option')),
        venue TEXT NOT NULL CHECK (venue IN ('local', 'webull')),
        quantity INTEGER NOT NULL CHECK (quantity >= 0), entry_price TEXT NOT NULL,
        exit_plan TEXT NOT NULL CHECK (json_valid(exit_plan)), high_water REAL,
        sizing TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(sizing)),
        gates TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(gates)),
        entry_job TEXT, entry_order INTEGER, entry_ref TEXT,
        created_at TEXT NOT NULL, opened_at TEXT, last_bar TEXT,
        status TEXT NOT NULL CHECK (status IN ('pending', 'open', 'exiting', 'closed', 'cancelled', 'error')),
        exit_reason TEXT, exit_order INTEGER, exit_ref TEXT, exit_attempts INTEGER NOT NULL DEFAULT 0,
        exit_at TEXT, exit_price TEXT, closed_at TEXT, note TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS automation_positions_active
       ON automation_positions(status, run)""",
)


def _migrate_primary_v2(connection):
    for statement in AUTOMATION_V2_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v2(connection):
    """The bars database has no automation state."""


# Version 3: per-profile presence for the Welcome back summary, plus time-bounded indexes so that summary reads
# only the away window (never a full-history scan).
PRESENCE_V3_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS profile_presence (
        profile_id TEXT PRIMARY KEY REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        last_seen_at TEXT NOT NULL, last_welcome_dismissed_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS paper_orders_account_submitted ON paper_orders(account_id, submitted_at)""",
    """CREATE INDEX IF NOT EXISTS paper_pnl_account_time ON paper_pnl(account_id, event_time)""",
    """CREATE INDEX IF NOT EXISTS paper_automation_jobs_book_cutoff ON paper_automation_jobs(book, cutoff)""",
    """CREATE INDEX IF NOT EXISTS paper_automation_runs_book_started ON paper_automation_runs(book, started_at)""",
    """CREATE INDEX IF NOT EXISTS automation_positions_book_closed ON automation_positions(book, closed_at)""",
    """CREATE INDEX IF NOT EXISTS tickets_book_submitted ON tickets(book, submitted)""",
)


def _migrate_primary_v3(connection):
    for statement in PRESENCE_V3_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v3(connection):
    """The bars database has no profiles."""


# Version 4: explicit opt-in server-side chart rendering for headless OpenAI automation runs.
def _migrate_primary_v4(connection):
    _add_column(connection, "automation_run_settings", "chart_image", "INTEGER NOT NULL DEFAULT 0")


def _migrate_bars_v4(connection):
    """The bars database has no automation state."""


# Version 5: deep price history for backtests (Schwab pricehistory and Massive aggregates), cached per source,
# plus the fetched-range coverage that lets get_history() request only missing ranges. Reads are time-bounded
# through the primary key (symbol, interval, ts_ms, source) or the per-source index.
HISTORY_V5_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS history_bars (
        symbol TEXT NOT NULL, interval TEXT NOT NULL, ts_ms INTEGER NOT NULL CHECK (ts_ms > 0),
        source TEXT NOT NULL CHECK (source IN ('schwab', 'massive')),
        open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
        volume REAL NOT NULL DEFAULT 0, vwap REAL, trades INTEGER,
        session TEXT NOT NULL CHECK (session IN ('regular', 'pre', 'post', 'overnight')),
        adjusted INTEGER NOT NULL DEFAULT 1 CHECK (adjusted IN (0, 1)),
        fetched_at_ms INTEGER NOT NULL,
        PRIMARY KEY (symbol, interval, ts_ms, source)
    ) WITHOUT ROWID""",
    """CREATE INDEX IF NOT EXISTS history_bars_source_time
       ON history_bars(symbol, interval, source, ts_ms)""",
    """CREATE TABLE IF NOT EXISTS history_coverage (
        symbol TEXT NOT NULL, interval TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('schwab', 'massive')),
        start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL CHECK (end_ms > start_ms),
        fetched_at_ms INTEGER NOT NULL,
        PRIMARY KEY (symbol, interval, source, start_ms)
    ) WITHOUT ROWID""",
)


def _migrate_primary_v5(connection):
    for statement in HISTORY_V5_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v5(connection):
    """History lives in the primary database only."""


# Version 6: per-horizon exit profiles. A run may carry a horizon (scalp, intraday, swing), an ExitProfile as JSON
# and the strategy-gate acknowledgement; a managed position carries its live exits.ExitState (stop, remaining
# quantity, scale-outs, break-even) as JSON. All nullable: runs and positions without a profile keep the fixed
# ExitPlan behaviour.
def _migrate_primary_v6(connection):
    for name, declaration in (
        ("horizon", "TEXT CHECK (horizon IS NULL OR horizon IN ('scalp', 'intraday', 'swing'))"),
        ("exit_profile", "TEXT CHECK (exit_profile IS NULL OR json_valid(exit_profile))"),
        ("gate_acknowledged", "INTEGER CHECK (gate_acknowledged IS NULL OR gate_acknowledged IN (0, 1))"),
    ):
        _add_column(connection, "automation_run_settings", name, declaration)
    _add_column(connection, "automation_positions", "exit_state",
                "TEXT CHECK (exit_state IS NULL OR json_valid(exit_state))")


def _migrate_bars_v6(connection):
    """The bars database has no automation state."""


# Version 7: Wave 7 strategy recommendations. A sweep run is recorded once; its scorecards are kept as the latest
# result per (symbol, horizon, interval, strategy) with the full scorecard JSON plus the compact out-of-sample inputs
# (per-fold net, optional per-trade net P&L) so a changed pass bar or tax rate re-scores on read without a new sweep.
# The pass bar and tax rate the owner chose live in a single-row settings table. Reads are bounded by the
# (horizon, symbol, passed, rank) index; nothing here scans history.
RECOMMEND_V7_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS strategy_sweeps (
        id TEXT PRIMARY KEY, generated_at TEXT NOT NULL, finished_at TEXT NOT NULL,
        horizons TEXT NOT NULL CHECK (json_valid(horizons)), symbols TEXT NOT NULL CHECK (json_valid(symbols)),
        config_hash TEXT, fetch INTEGER NOT NULL DEFAULT 0 CHECK (fetch IN (0, 1)),
        pass_bar TEXT NOT NULL CHECK (json_valid(pass_bar)), tax_rate REAL NOT NULL,
        summary TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(summary))
    )""",
    """CREATE INDEX IF NOT EXISTS strategy_sweeps_generated ON strategy_sweeps(generated_at)""",
    """CREATE TABLE IF NOT EXISTS strategy_scorecards (
        symbol TEXT NOT NULL, horizon TEXT NOT NULL CHECK (horizon IN ('scalp', 'intraday', 'swing')),
        interval TEXT NOT NULL, strategy TEXT NOT NULL,
        sweep_id TEXT NOT NULL REFERENCES strategy_sweeps(id),
        generated_at TEXT NOT NULL, passed INTEGER NOT NULL CHECK (passed IN (0, 1)), rank INTEGER,
        expectancy_after_tax REAL, fold_fraction REAL, deflated_t REAL,
        scorecard TEXT NOT NULL CHECK (json_valid(scorecard)),
        oos_pnls TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(oos_pnls)),
        fold_net TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(fold_net)),
        detail TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail)),
        PRIMARY KEY (symbol, horizon, interval, strategy)
    )""",
    """CREATE INDEX IF NOT EXISTS strategy_scorecards_lookup
       ON strategy_scorecards(horizon, symbol, passed, rank)""",
    """CREATE INDEX IF NOT EXISTS strategy_scorecards_generated ON strategy_scorecards(horizon, generated_at)""",
    """CREATE TABLE IF NOT EXISTS strategy_gate_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        pass_bar TEXT NOT NULL CHECK (json_valid(pass_bar)), tax_rate REAL NOT NULL,
        updated_at TEXT NOT NULL
    )""",
)


def _migrate_primary_v7(connection):
    for statement in RECOMMEND_V7_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v7(connection):
    """Recommendations live in the primary database only."""


# Version 8: normalized signal parameters selected by a sweep recommendation. Nullable preserves the legacy
# live modes for runs started without params; explicit parameterized runs resume with the exact registry settings.
def _migrate_primary_v8(connection):
    _add_column(connection, "automation_run_settings", "params_json",
                "TEXT CHECK (params_json IS NULL OR json_valid(params_json))")


def _migrate_bars_v8(connection):
    """Automation settings live in the primary database only."""


# Version 9: local workstation credentials, revocable server-side sessions and
# versioned onboarding preferences. auth.py supplies scrypt password digests
# and SHA-256 token digests, so raw passwords and bearer tokens never reach disk.
AUTH_V9_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS profile_credentials (
        profile_id TEXT PRIMARY KEY REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        login TEXT NOT NULL COLLATE NOCASE UNIQUE,
        password_salt BLOB NOT NULL,
        password_hash BLOB NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_login_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS auth_sessions (
        token_hash TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS auth_sessions_profile_expiry
       ON auth_sessions(profile_id, expires_at)""",
    """CREATE TABLE IF NOT EXISTS account_preferences (
        profile_id TEXT PRIMARY KEY REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        version INTEGER NOT NULL CHECK(version > 0),
        preferences_json TEXT NOT NULL CHECK(json_valid(preferences_json)),
        updated_at TEXT NOT NULL
    )""",
)


def _migrate_primary_v9(connection):
    for statement in AUTH_V9_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v9(connection):
    """Accounts live in the primary database only."""


PRIMARY_MIGRATIONS = {
    1: _migrate_primary_v1,
    2: _migrate_primary_v2,
    3: _migrate_primary_v3,
    4: _migrate_primary_v4,
    5: _migrate_primary_v5,
    6: _migrate_primary_v6,
    7: _migrate_primary_v7,
    8: _migrate_primary_v8,
    9: _migrate_primary_v9,
}
BARS_MIGRATIONS = {
    1: _migrate_bars_v1,
    2: _migrate_bars_v2,
    3: _migrate_bars_v3,
    4: _migrate_bars_v4,
    5: _migrate_bars_v5,
    6: _migrate_bars_v6,
    7: _migrate_bars_v7,
    8: _migrate_bars_v8,
    9: _migrate_bars_v9,
}


def _schema_kind(connection):
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_metadata'"
    ).fetchone()
    if not exists:
        return None
    row = connection.execute("SELECT kind, version FROM schema_metadata").fetchone()
    return tuple(row) if row else None


def _schema_state(connection):
    return connection.execute("PRAGMA user_version").fetchone()[0], _schema_kind(connection)


def _validate_schema_state(current, metadata, kind):
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {current} is newer than supported version {SCHEMA_VERSION}."
        )
    if metadata is None:
        if current:
            raise RuntimeError(f"Database has unrecognized nonzero schema version {current}.")
        return
    existing_kind, metadata_version = metadata
    if existing_kind != kind:
        raise RuntimeError(f"Database is {existing_kind}, not {kind}.")
    if metadata_version != current:
        raise RuntimeError(
            f"Database schema metadata version {metadata_version} does not match user_version {current}."
        )


def _enable_wal(connection, path):
    delays = (0.01, 0.02, 0.05, 0.1, 0.2, 0.4, 0.8)
    for attempt in range(len(delays) + 1):
        try:
            journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if journal_mode.lower() != "wal":
                raise RuntimeError(f"Could not enable SQLite WAL mode for {path}.")
            return
        except sqlite3.OperationalError as error:
            transient = any(token in str(error).lower() for token in ("locked", "busy"))
            if not transient or attempt == len(delays):
                raise
            time.sleep(delays[attempt])


def migrate_database(db_path: Path, kind: str = PRIMARY) -> None:
    """Upgrade one database atomically and leave it in persistent WAL mode."""
    if kind not in (PRIMARY, BARS):
        raise ValueError("Unknown database kind.")
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    migrations = PRIMARY_MIGRATIONS if kind == PRIMARY else BARS_MIGRATIONS
    with closing(sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)) as connection:
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys = ON")
        _enable_wal(connection, path)
        try:
            connection.execute("BEGIN")
            current, metadata = _schema_state(connection)
            _validate_schema_state(current, metadata, kind)
            if current == SCHEMA_VERSION:
                connection.commit()
                return
            connection.rollback()
            connection.execute("BEGIN IMMEDIATE")
            current, metadata = _schema_state(connection)
            _validate_schema_state(current, metadata, kind)
            if current == SCHEMA_VERSION:
                connection.commit()
                return
            for version in range(current + 1, SCHEMA_VERSION + 1):
                migrations[version](connection)
                connection.execute(f"PRAGMA user_version = {version}")
            if metadata is None:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS schema_metadata (
                        kind TEXT PRIMARY KEY, version INTEGER NOT NULL
                    )"""
                )
                connection.execute("INSERT INTO schema_metadata VALUES (?, ?)", (kind, SCHEMA_VERSION))
            else:
                connection.execute("UPDATE schema_metadata SET version = ?", (SCHEMA_VERSION,))
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"SQLite foreign key check failed: {violations[:3]}")
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
