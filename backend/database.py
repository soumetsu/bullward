"""Versioned SQLite schema migration for Bullward's local databases."""

from contextlib import closing
from pathlib import Path
import sqlite3
import time


PRIMARY = "primary"
BARS = "bars"
SCHEMA_VERSION = 23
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


# Version 10: Tier-2 AI provider routing (backend/ai_router.py). One row per routed task overrides the registry's
# default provider and fallback; task '*' holds the daily spend cap. The usage ledger keeps one small row per UTC
# day, provider and task (provider 'none' counts calls refused by the spend cap). Costs are estimates.
AI_ROUTER_V10_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ai_provider_settings (
        task TEXT PRIMARY KEY,
        provider TEXT CHECK (provider IS NULL OR provider IN ('deepseek', 'openai')),
        fallback TEXT CHECK (fallback IS NULL OR fallback IN ('deepseek', 'openai', 'none')),
        daily_cap_usd REAL CHECK (daily_cap_usd IS NULL OR daily_cap_usd >= 0),
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ai_usage_daily (
        day TEXT NOT NULL,
        provider TEXT NOT NULL CHECK (provider IN ('deepseek', 'openai', 'none')),
        task TEXT NOT NULL,
        calls INTEGER NOT NULL DEFAULT 0 CHECK (calls >= 0),
        input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
        output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
        est_cost_usd REAL NOT NULL DEFAULT 0 CHECK (est_cost_usd >= 0),
        fallbacks INTEGER NOT NULL DEFAULT 0 CHECK (fallbacks >= 0),
        errors INTEGER NOT NULL DEFAULT 0 CHECK (errors >= 0),
        PRIMARY KEY (day, provider, task)
    )""",
    """CREATE TABLE IF NOT EXISTS ai_spend_reservations (
        id TEXT PRIMARY KEY,
        day TEXT NOT NULL,
        est_cost_usd REAL NOT NULL CHECK (est_cost_usd >= 0)
    )""",
    "CREATE INDEX IF NOT EXISTS ai_spend_reservations_day ON ai_spend_reservations(day)",
    """CREATE TABLE IF NOT EXISTS quick_scan_settings (
        id INTEGER PRIMARY KEY CHECK (id=1),
        enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
        minutes INTEGER NOT NULL CHECK (minutes BETWEEN 2 AND 30)
    )""",
    """CREATE TABLE IF NOT EXISTS quick_scan_runs (
        id INTEGER PRIMARY KEY,
        profile TEXT NOT NULL REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL,
        rows_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(rows_json))
    )""",
    "CREATE INDEX IF NOT EXISTS quick_scan_runs_profile ON quick_scan_runs(profile, id DESC)",
    """CREATE TABLE IF NOT EXISTS quick_scan_latest (
        profile TEXT NOT NULL REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        symbol TEXT NOT NULL,
        scan_id INTEGER NOT NULL,
        row_json TEXT NOT NULL CHECK (json_valid(row_json)),
        PRIMARY KEY(profile, symbol)
    )""",
    "CREATE INDEX IF NOT EXISTS quick_scan_latest_symbol ON quick_scan_latest(symbol, scan_id DESC)",
)


def _migrate_primary_v10(connection):
    for statement in AI_ROUTER_V10_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v10(connection):
    """AI provider settings and usage live in the primary database only."""


def _migrate_primary_v11(connection):
    statements = (
        """CREATE TABLE scanner_membership (
            run TEXT PRIMARY KEY REFERENCES paper_automation_runs(id) ON DELETE CASCADE,
            enabled_since TEXT, managed_json TEXT NOT NULL DEFAULT '[]',
            streaks_json TEXT NOT NULL DEFAULT '{}', changes_json TEXT NOT NULL DEFAULT '[]'
        )""",
        """CREATE TABLE scanner_exit_targets (
            job TEXT PRIMARY KEY REFERENCES paper_automation_jobs(id) ON DELETE CASCADE,
            position TEXT NOT NULL REFERENCES automation_positions(id) ON DELETE CASCADE
        )""",
        """CREATE TABLE scanner_last_fill (
            book TEXT NOT NULL REFERENCES paper_accounts(id) ON DELETE CASCADE,
            code TEXT NOT NULL, instrument TEXT NOT NULL, ref TEXT NOT NULL,
            PRIMARY KEY(book, code, instrument)
        )""",
        """CREATE TRIGGER scanner_stock_fill AFTER INSERT ON paper_fills BEGIN
            INSERT INTO scanner_last_fill
                SELECT account_id, symbol, 'stock', CAST(id AS TEXT) FROM paper_orders WHERE id=new.order_id
                ON CONFLICT(book, code, instrument) DO UPDATE SET ref=excluded.ref;
        END""",
        """CREATE TRIGGER scanner_option_fill AFTER INSERT ON tickets WHEN new.status='filled'
            AND NOT EXISTS(SELECT 1 FROM sandbox_book WHERE book=new.book) BEGIN
            INSERT INTO scanner_last_fill VALUES(new.book, new.code, 'option', new.id)
                ON CONFLICT(book, code, instrument) DO UPDATE SET ref=excluded.ref;
        END""",
        """CREATE INDEX scanner_pending_orders ON paper_orders(account_id, symbol) WHERE status='pending'""",
        """CREATE INDEX scanner_active_jobs ON paper_automation_jobs(run_id, symbol)
           WHERE status IN ('preparing','awaiting_capture','analyzing','pending','routing','submitted')""",
        """CREATE INDEX scanner_active_positions ON automation_positions(book, symbol, code)
           WHERE status IN ('pending','open','exiting','error')""",
    )
    for statement in statements:
        connection.execute(statement)


def _migrate_bars_v11(connection):
    """Scanner membership and local fill provenance live in the primary database."""


# Version 12 (Prompt 78 E): Tier-2 per-ticker strategy selection history for auto-selected runs, the run's
# selection mode and AI trade review flag, and the strategy that opened each managed position (its exits follow
# that strategy even after the selection changes). Prompt 79 E2 adds pause/resume state and events plus the entry
# engine heartbeat. Self-contained so it can be renumbered at merge.
SELECTION_V12_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS strategy_selections (
        id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES paper_automation_runs(id), symbol TEXT NOT NULL,
        horizon TEXT, interval TEXT NOT NULL, chosen_at TEXT NOT NULL, since TEXT NOT NULL,
        trigger TEXT NOT NULL CHECK (trigger IN ('start', 'schedule', 'owner', 'confirm', 'resume')),
        status TEXT NOT NULL CHECK (status IN ('active', 'awaiting_confirmation')),
        source TEXT NOT NULL CHECK (source IN ('ai', 'deterministic', 'owner')),
        changed INTEGER NOT NULL DEFAULT 0,
        active_json TEXT NOT NULL CHECK (json_valid(active_json)),
        proposal_json TEXT CHECK (proposal_json IS NULL OR json_valid(proposal_json)),
        check_provider TEXT, check_model TEXT, pick_provider TEXT, pick_model TEXT,
        fallback INTEGER NOT NULL DEFAULT 0, est_cost_usd REAL NOT NULL DEFAULT 0,
        regime TEXT, catalyst TEXT, rationale TEXT,
        candidates_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(candidates_json)),
        features_json TEXT CHECK (features_json IS NULL OR json_valid(features_json)),
        error TEXT,
        shortlist_json TEXT CHECK (shortlist_json IS NULL OR json_valid(shortlist_json)),
        last_pick_at TEXT,
        evidence_revision TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS strategy_selections_run_symbol
       ON strategy_selections(run, symbol, chosen_at)""",
    """CREATE INDEX IF NOT EXISTS strategy_selections_revision ON strategy_selections(run, symbol)""",
    # Prompt 79 E2: pause, resume and downtime-continue events of a live run (who, when, elapsed time and the
    # deterministic feasibility result), and the entry engine's heartbeat used to detect backend downtime.
    """CREATE TABLE IF NOT EXISTS automation_run_events (
        id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES paper_automation_runs(id),
        kind TEXT NOT NULL CHECK (kind IN ('pause', 'resume', 'auto_pause', 'continue')),
        at TEXT NOT NULL, actor TEXT NOT NULL CHECK (actor IN ('owner', 'system')),
        elapsed_seconds INTEGER, reason TEXT,
        context_json TEXT CHECK (context_json IS NULL OR json_valid(context_json)),
        feasibility_json TEXT CHECK (feasibility_json IS NULL OR json_valid(feasibility_json))
    )""",
    """CREATE INDEX IF NOT EXISTS automation_run_events_run ON automation_run_events(run, at)""",
    """CREATE INDEX IF NOT EXISTS paper_automation_jobs_run_status ON paper_automation_jobs(run_id, status)""",
    """CREATE INDEX IF NOT EXISTS tickets_unresolved_automated_buys ON tickets(book, job)
       WHERE side='BUY' AND job IS NOT NULL
         AND status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""",
    """CREATE INDEX IF NOT EXISTS automation_positions_book_symbol_active
       ON automation_positions(book, symbol) WHERE status IN ('pending','open','exiting','error')""",
    """CREATE INDEX IF NOT EXISTS automation_positions_entry_ref ON automation_positions(entry_ref)""",
    """CREATE TABLE IF NOT EXISTS engine_heartbeat (name TEXT PRIMARY KEY, at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS automation_recovery_context (
        run TEXT PRIMARY KEY REFERENCES paper_automation_runs(id) ON DELETE CASCADE, at TEXT NOT NULL,
        context_json TEXT NOT NULL CHECK (json_valid(context_json))
    )""",
)


def _migrate_primary_v12(connection):
    for statement in SELECTION_V12_SCHEMA:
        connection.execute(statement)
    _add_column(connection, "automation_run_settings", "selection", "TEXT CHECK (selection IS NULL OR selection = 'auto')")
    _add_column(connection, "automation_run_settings", "ai_review", "INTEGER NOT NULL DEFAULT 0")
    _add_column(connection, "automation_positions", "entry_strategy", "TEXT")
    _add_column(connection, "automation_positions", "entry_params",
                "TEXT CHECK (entry_params IS NULL OR json_valid(entry_params))")
    # Pause (Prompt 79 E2): a paused run stays enabled (Stop ends it) but claims nothing; resumed_at bounds which
    # candles a resumed run may claim, so candles that closed while it was paused are never replayed.
    _add_column(connection, "paper_automation_runs", "paused_at", "TEXT")
    _add_column(connection, "paper_automation_runs", "paused_by",
                "TEXT CHECK (paused_by IS NULL OR paused_by IN ('owner', 'system'))")
    _add_column(connection, "paper_automation_runs", "pause_reason", "TEXT")
    _add_column(connection, "paper_automation_runs", "resumed_at", "TEXT")


def _migrate_bars_v12(connection):
    """Strategy selection lives in the primary database only."""


def _migrate_primary_v13(connection):
    statements = (
        """CREATE TABLE standing_runtime (id INTEGER PRIMARY KEY CHECK(id=1))""",
        """CREATE TABLE standing_portfolio_days (
            book TEXT REFERENCES paper_accounts(id) ON DELETE CASCADE, session TEXT,
            started_at TEXT NOT NULL, baseline TEXT NOT NULL, equity TEXT NOT NULL, peak TEXT NOT NULL,
            drawdown REAL NOT NULL DEFAULT 0, blocked_at TEXT, reason TEXT,
            PRIMARY KEY(book, session))""",
        """CREATE TABLE standing_account_days (
            profile TEXT REFERENCES workstation_profiles(id) ON DELETE CASCADE, session TEXT,
            blocked_at TEXT NOT NULL, PRIMARY KEY(profile, session))""",
        """CREATE TABLE standing_run_days (
            run TEXT REFERENCES paper_automation_runs(id) ON DELETE CASCADE, session TEXT,
            opened TEXT NOT NULL, closed TEXT NOT NULL, prepared_at TEXT NOT NULL,
            version INTEGER NOT NULL, metrics TEXT CHECK(metrics IS NULL OR json_valid(metrics)),
            PRIMARY KEY(run, session))""",
        "CREATE INDEX standing_unfinished_days ON standing_run_days(closed) WHERE metrics IS NULL",
        """CREATE TABLE standing_versions (
            run TEXT REFERENCES paper_automation_runs(id) ON DELETE CASCADE, version INTEGER,
            created_at TEXT NOT NULL, settings TEXT NOT NULL CHECK(json_valid(settings)),
            changed TEXT NOT NULL CHECK(json_valid(changed)), PRIMARY KEY(run, version))""",
        """CREATE TABLE standing_templates (
            id TEXT PRIMARY KEY, profile TEXT NOT NULL REFERENCES workstation_profiles(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE, settings TEXT NOT NULL CHECK(json_valid(settings)),
            UNIQUE(profile, name))""",
        """CREATE TABLE standing_exit_fills (
            ref TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES paper_automation_runs(id) ON DELETE CASCADE,
            strategy TEXT, at TEXT NOT NULL, realized TEXT NOT NULL, risk TEXT, reason TEXT)""",
        "CREATE INDEX standing_exits_by_day ON standing_exit_fills(run, at)",
        "CREATE INDEX standing_exits_by_strategy ON standing_exit_fills(run, strategy, at)",
        """CREATE TABLE standing_forced_strategies (
            run TEXT REFERENCES paper_automation_runs(id) ON DELETE CASCADE, session TEXT, strategy TEXT,
            at TEXT NOT NULL, PRIMARY KEY(run, session, strategy))""",
        "CREATE INDEX standing_contributions ON portfolio_contributions(portfolio_id, added_at)",
        "CREATE INDEX standing_closed_positions ON automation_positions(run, closed_at)",
        "CREATE INDEX standing_jobs_cutoff ON paper_automation_jobs(run_id, cutoff)",
        "CREATE INDEX standing_selection_day ON strategy_selections(run, chosen_at)",
        "CREATE INDEX IF NOT EXISTS paper_pnl_account_id ON paper_pnl(account_id, id)",
    )
    for statement in statements:
        connection.execute(statement)
    _add_column(connection, "paper_automation_jobs", "settings_version", "INTEGER")
    _add_column(connection, "strategy_selections", "cycle_trigger", "TEXT")


def _migrate_bars_v13(connection):
    """Standing automation uses the primary database."""


def _import_tables(connection):
    """CSV imports (Prompt 87 B-be): one row per applied import, and one per holding a portfolio import changed.
    Paper only: a target is a paper portfolio or a watchlist, so neither table can hold a live account id.

    An adjustment is an in-kind external flow, never a fill or an order. ``value`` is the change in the position's
    displayed value and ``basis`` the change in its cost basis; ``price`` and ``source`` say how it was valued.
    ``equity_value`` is the same change as the standing run's equity measures it (see standing._equity). ``last_order``
    is the book's newest paper order at the time, so later fills of the symbol are the ones with a higher order id."""
    statements = (
        """CREATE TABLE import_batches (
            id TEXT PRIMARY KEY, book TEXT REFERENCES paper_portfolios(id) ON DELETE CASCADE,
            watchlist TEXT REFERENCES watchlists(id) ON DELETE CASCADE,
            mode TEXT NOT NULL CHECK (mode IN ('replace', 'update', 'append')),
            sha256 TEXT NOT NULL, added INTEGER NOT NULL CHECK (added >= 0),
            modified INTEGER NOT NULL CHECK (modified >= 0), removed INTEGER NOT NULL CHECK (removed >= 0),
            unchanged INTEGER NOT NULL CHECK (unchanged >= 0), rejected INTEGER NOT NULL CHECK (rejected >= 0),
            applied_at TEXT NOT NULL,
            profile TEXT NOT NULL REFERENCES workstation_profiles(id) ON DELETE CASCADE,
            UNIQUE (id, book), CHECK ((book IS NULL) <> (watchlist IS NULL))
        )""",
        "CREATE INDEX import_batches_book ON import_batches(book, applied_at)",
        "CREATE INDEX import_batches_watchlist ON import_batches(watchlist, applied_at)",
        """CREATE TABLE portfolio_adjustments (
            id INTEGER PRIMARY KEY, book TEXT NOT NULL REFERENCES paper_portfolios(id) ON DELETE CASCADE,
            batch TEXT NOT NULL, symbol TEXT NOT NULL,
            quantity INTEGER NOT NULL, price TEXT NOT NULL, value TEXT NOT NULL, basis TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('mark', 'csv', 'import', 'basis')),
            equity_value TEXT NOT NULL, last_order INTEGER NOT NULL, applied_at TEXT NOT NULL, UNIQUE (batch, symbol),
            FOREIGN KEY (batch, book) REFERENCES import_batches(id, book) ON DELETE CASCADE
        )""",
        "CREATE INDEX portfolio_adjustments_time ON portfolio_adjustments(book, applied_at)",
        "CREATE INDEX portfolio_adjustments_symbol ON portfolio_adjustments(book, symbol, applied_at)",
        # An import reads the portfolio's newest order id inside its write transaction: one seek, as the rowid orders
        # the entries of an account.
        "CREATE INDEX paper_orders_account_id ON paper_orders(account_id)",
        # The import guard asks for unfinished tickets inside its write transaction.
        """CREATE INDEX tickets_working ON tickets(book, code)
           WHERE status NOT IN ('filled','cancelled','canceled','rejected','expired','failed')""",
    )
    for statement in statements:
        connection.execute(statement)


def _migrate_primary_v14(connection):
    _import_tables(connection)


def _migrate_bars_v14(connection):
    """Imports live in the primary database only."""


def _decimal(column, top="1000000000000"):
    """CHECK text for a plain, bounded, non-negative decimal kept as text: digits and at most one point."""
    return (f"typeof({column})='text' AND length({column})<=32 AND {column} GLOB '[0-9]*' AND {column} NOT GLOB '*[^0-9.]*' "
            f"AND {column} NOT GLOB '*.*.*' AND {column} NOT GLOB '*.' AND CAST({column} AS REAL)<={top}")


_OCC = "'[A-Z]*[0-9][0-9][0-9][0-9][0-9][0-9][CP][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'"
_OTHER = "SELECT RAISE(ABORT, 'This account id exists in the other environment.')"


def _live_tables(connection):
    """LIVE accounts (Prompt 87 C-be): the registry of broker and manually tracked accounts, apart from every paper table.

    No raw broker identifier is stored, only a keyed fingerprint and a mask. ``execution`` is ``none`` or ``locked``: no
    value in this schema allows an order. ``account_class`` is what the owner says about a broker account: brokers do not
    reliably tell a retirement account from a taxable one, so ``locked`` needs the owner's "taxable". Rows are archived, never deleted. Holdings, cash, imports and split valuations
    exist for manual accounts only; of a broker account at most one total per trading date is kept."""
    statements = (
        f"""CREATE TABLE live_accounts (
            id TEXT PRIMARY KEY NOT NULL CHECK (typeof(id)='text' AND length(id)=35 AND substr(id,1,3)='lv_'
                                                AND substr(id,4) NOT GLOB '*[^0-9a-f]*'),
            profile TEXT NOT NULL REFERENCES workstation_profiles(id),
            kind TEXT NOT NULL, provider TEXT NOT NULL, name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 48),
            fingerprint TEXT CHECK (fingerprint IS NULL OR (length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*')),
            mask TEXT,
            account_type TEXT NOT NULL DEFAULT 'unknown' CHECK (account_type IN ('cash', 'margin', 'ira', 'unknown')),
            account_class TEXT CHECK (account_class IN ('taxable', 'retirement')),
            capabilities TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(capabilities)),
            execution TEXT NOT NULL DEFAULT 'none' CHECK (execution IN ('none', 'locked')),
            manual_cash TEXT CHECK (manual_cash IS NULL OR ({_decimal("manual_cash")})), manual_cash_at TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
            created_at TEXT NOT NULL, archived_at TEXT,
            UNIQUE (id, kind),
            CHECK ((kind='manual' AND provider='manual' AND fingerprint IS NULL AND mask IS NULL)
                OR (kind='broker' AND provider IN ('schwab', 'webull') AND fingerprint IS NOT NULL AND mask IS NOT NULL)),
            CHECK (kind='manual' OR (manual_cash IS NULL AND manual_cash_at IS NULL)),
            CHECK ((manual_cash IS NULL) = (manual_cash_at IS NULL)),
            CHECK ((kind='broker') = (account_class IS NOT NULL)),
            CHECK (kind='manual' OR (account_class='retirement') = (account_type='ira')),
            CHECK (execution='none' OR (kind='broker' AND account_class='taxable' AND account_type IN ('cash', 'margin'))),
            CHECK ((status='archived') = (archived_at IS NOT NULL))
        )""",
        """CREATE UNIQUE INDEX live_accounts_linked ON live_accounts(provider, fingerprint)
           WHERE fingerprint IS NOT NULL AND status='active'""",
        "CREATE INDEX live_accounts_profile ON live_accounts(profile, status)",
        # The workstation has one login per provider. ``token_owner`` is the profile it belongs to: for Schwab the one that
        # signed in, for Webull the first that connected. Only that profile can connect it, and a disconnect changes neither.
        # ``connected_at`` is set while the owner has it connected.
        """CREATE TABLE broker_bindings (
            provider TEXT PRIMARY KEY NOT NULL CHECK (provider IN ('schwab', 'webull')),
            token_owner TEXT REFERENCES workstation_profiles(id), owned_at TEXT,
            connected_at TEXT, disconnected_at TEXT,
            CHECK (connected_at IS NULL OR (token_owner IS NOT NULL AND disconnected_at IS NULL))
        )""",
        f"""CREATE TABLE manual_holdings (
            account TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'manual' CHECK (kind='manual'),
            instrument TEXT NOT NULL CHECK (instrument GLOB '[A-Z]*' AND instrument NOT GLOB '*[^A-Z0-9.-]*'),
            asset_type TEXT NOT NULL CHECK (asset_type IN ('equity', 'option')),
            quantity TEXT NOT NULL CHECK ({_decimal("quantity")} AND CAST(quantity AS REAL)>0),
            cost_basis TEXT CHECK (cost_basis IS NULL OR ({_decimal("cost_basis")})),
            underlying TEXT, expiry TEXT, strike TEXT, option_type TEXT, multiplier INTEGER, updated_at TEXT NOT NULL,
            PRIMARY KEY (account, instrument), FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind),
            CHECK ((asset_type='equity' AND instrument NOT GLOB {_OCC} AND underlying IS NULL AND expiry IS NULL
                    AND strike IS NULL AND option_type IS NULL AND multiplier IS NULL)
                OR (asset_type='option' AND instrument GLOB {_OCC} AND underlying IS NOT NULL AND expiry IS NOT NULL
                    AND strike IS NOT NULL AND option_type IS NOT NULL AND option_type IN ('CALL', 'PUT')
                    AND multiplier IS NOT NULL AND multiplier>0))
        )""",
        f"""CREATE TABLE manual_valuations (
            account TEXT NOT NULL, kind TEXT NOT NULL,
            day TEXT NOT NULL CHECK (day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
            equity TEXT NOT NULL CHECK ({_decimal("ltrim(equity, '-')", "1000000000000000")} AND equity NOT GLOB '--*'),
            cash TEXT CHECK (cash IS NULL OR ({_decimal("cash")})),
            positions_value TEXT CHECK (positions_value IS NULL OR ({_decimal("positions_value", "1000000000000000")})),
            source TEXT NOT NULL, as_of TEXT NOT NULL,
            PRIMARY KEY (account, day), FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind),
            CHECK ((kind='manual' AND source IN ('marks', 'partial'))
                OR (kind='broker' AND source='broker' AND cash IS NULL AND positions_value IS NULL))
        )""",
        """CREATE TABLE manual_imports (
            id TEXT PRIMARY KEY NOT NULL, account TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'manual' CHECK (kind='manual'),
            mode TEXT NOT NULL CHECK (mode IN ('replace', 'update', 'append')), sha256 TEXT NOT NULL,
            added INTEGER NOT NULL CHECK (added >= 0), modified INTEGER NOT NULL CHECK (modified >= 0),
            removed INTEGER NOT NULL CHECK (removed >= 0), unchanged INTEGER NOT NULL CHECK (unchanged >= 0),
            rejected INTEGER NOT NULL CHECK (rejected >= 0), applied_at TEXT NOT NULL,
            FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind)
        )""",
        "CREATE INDEX manual_imports_account ON manual_imports(account, applied_at)",
        *(f"""CREATE TRIGGER {table}_not_live_{event} BEFORE {when} ON {table}
              WHEN EXISTS (SELECT 1 FROM live_accounts WHERE id=new.id) BEGIN {_OTHER}; END"""
          for table in ("paper_accounts", "paper_portfolios")
          for event, when in (("insert", "INSERT"), ("update", "UPDATE OF id"))),
        *(f"""CREATE TRIGGER live_accounts_not_paper_{event} BEFORE {when} ON live_accounts
              WHEN EXISTS (SELECT 1 FROM paper_accounts WHERE id=new.id)
                OR EXISTS (SELECT 1 FROM paper_portfolios WHERE id=new.id) BEGIN {_OTHER}; END"""
          for event, when in (("insert", "INSERT"), ("update", "UPDATE OF id"))),
        # Holds whatever removes a profile and also on a connection that does not enforce foreign keys.
        *(f"""CREATE TRIGGER profile_keeps_live_accounts_{event} BEFORE {when} ON workstation_profiles
              WHEN EXISTS (SELECT 1 FROM live_accounts WHERE profile=old.id)
                OR EXISTS (SELECT 1 FROM broker_bindings WHERE token_owner=old.id)
              BEGIN SELECT RAISE(ABORT, 'This profile owns LIVE accounts, so it cannot be removed.'); END"""
          for event, when in (("delete", "DELETE"), ("update", "UPDATE OF id"))),
    )
    for statement in statements:
        connection.execute(statement)


def _migrate_primary_v15(connection):
    _live_tables(connection)


def _migrate_bars_v15(connection):
    """LIVE accounts live in the primary database only."""


def _live_execution_tables(connection):
    """Owner-entered LIVE orders (Prompt 87 E-be): order intents, their history, switches and limits.

    Nothing here allows an order by itself: ``live_execution`` checks its code constant before every request. A broker
    order id is kept only as its keyed fingerprint (``broker_ref``). An intent is written once: it starts as ``prepared``,
    is sent at most once, keeps its terms and its broker order for good, and never leaves a final state."""
    final = "('void', 'rejected', 'filled', 'cancelled', 'expired')"
    terms = ("id", "profile", "account", "kind", "generation", "session", "batch", "role", "instrument", "asset_type", "side",
             "effect", "quantity", "order_type", "limit_price", "stop_price", "time_in_force", "trading_session",
             "payload_hash", "idempotency_key", "reserved_amount", "reserved_quantity", "typed_text", "consent_expires_at",
             "created_at")

    def price(column):
        return f"{column} TEXT CHECK ({column} IS NULL OR ({_decimal(column, '1000000')} AND CAST({column} AS REAL)>0))"

    def abort(name, when, condition, message):
        return f"CREATE TRIGGER {name} BEFORE {when} WHEN {condition} BEGIN SELECT RAISE(ABORT, '{message}'); END"

    statements = (
        f"""CREATE TABLE live_risk_limits (
            account TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL DEFAULT 'broker' CHECK (kind='broker'),
            max_order_notional TEXT NOT NULL CHECK ({_decimal("max_order_notional")} AND CAST(max_order_notional AS REAL)>0),
            max_market_notional TEXT NOT NULL CHECK ({_decimal("max_market_notional")} AND CAST(max_market_notional AS REAL)>0
                AND CAST(max_market_notional AS REAL)<=CAST(max_order_notional AS REAL)),
            max_position_pct TEXT NOT NULL CHECK ({_decimal("max_position_pct", "100")} AND CAST(max_position_pct AS REAL)>0),
            max_open_orders INTEGER NOT NULL CHECK (typeof(max_open_orders)='integer' AND max_open_orders BETWEEN 1 AND 100),
            daily_loss_pct TEXT NOT NULL CHECK ({_decimal("daily_loss_pct", "100")} AND CAST(daily_loss_pct AS REAL)>0),
            options_allowed INTEGER NOT NULL DEFAULT 0 CHECK (options_allowed IN (0, 1)), updated_at TEXT NOT NULL,
            FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind)
        )""",
        # One row for the workstation (the kill switch) and one for each account that was ever activated.
        """CREATE TABLE live_execution_state (
            scope TEXT PRIMARY KEY NOT NULL, account TEXT, kind TEXT CHECK (kind IS NULL OR kind='broker'),
            killed INTEGER NOT NULL DEFAULT 0 CHECK (killed IN (0, 1)), killed_at TEXT, kill_reason TEXT,
            activated_at TEXT, generation TEXT, confirmation_hash TEXT,
            limits TEXT CHECK (limits IS NULL OR json_valid(limits)),
            rearm_needed INTEGER NOT NULL DEFAULT 1 CHECK (rearm_needed IN (0, 1)), updated_at TEXT NOT NULL,
            FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind),
            CHECK ((scope='global' AND account IS NULL AND kind IS NULL AND activated_at IS NULL)
                OR (account IS NOT NULL AND scope=account AND kind IS NOT NULL AND killed=0)),
            CHECK (activated_at IS NULL OR (generation IS NOT NULL AND confirmation_hash IS NOT NULL AND limits IS NOT NULL)),
            CHECK (killed=0 OR killed_at IS NOT NULL)
        )""",
        "INSERT INTO live_execution_state (scope, updated_at) VALUES ('global', '')",
        # Only an account the owner calls taxable, and the broker cash or margin, is ever active. Losing either ends it.
        *(abort(f"live_activation_needs_taxable_{event}", f"{when} ON live_execution_state",
                "new.activated_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM live_accounts WHERE id=new.account AND execution='locked')",
                "Only a taxable cash or margin account can be activated.")
          for event, when in (("insert", "INSERT"), ("update", "UPDATE OF activated_at, scope, account, kind"))),
        """CREATE TRIGGER live_activation_ends_with_execution AFTER UPDATE OF execution ON live_accounts
           WHEN new.execution<>'locked' AND old.execution='locked'
           BEGIN UPDATE live_execution_state SET activated_at=NULL, rearm_needed=1 WHERE account=new.id; END""",
        abort("live_activation_keeps_its_account", "UPDATE OF id ON live_accounts",
              "new.id<>old.id AND EXISTS (SELECT 1 FROM live_execution_state WHERE account IN (old.id, new.id))",
              "An account with an activation keeps its id."),
        f"""CREATE TABLE live_order_intents (
            id TEXT PRIMARY KEY NOT NULL CHECK (length(id)=32 AND id NOT GLOB '*[^0-9a-f]*'),
            profile TEXT NOT NULL REFERENCES workstation_profiles(id),
            account TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'broker' CHECK (kind='broker'),
            generation TEXT NOT NULL, session TEXT NOT NULL, batch TEXT,
            role TEXT NOT NULL CHECK (role IN ('entry', 'exit')),
            instrument TEXT NOT NULL CHECK (instrument GLOB '[A-Z]*' AND instrument NOT GLOB '*[^A-Z0-9.-]*'),
            asset_type TEXT NOT NULL CHECK (asset_type IN ('equity', 'option')),
            side TEXT NOT NULL, effect TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (typeof(quantity)='integer' AND quantity BETWEEN 1 AND 1000000),
            order_type TEXT NOT NULL CHECK (order_type IN ('limit', 'market', 'stop', 'stop_limit')),
            {price("limit_price")}, {price("stop_price")},
            time_in_force TEXT NOT NULL CHECK (time_in_force IN ('day', 'gtc')),
            trading_session TEXT NOT NULL CHECK (trading_session='normal'),
            payload_hash TEXT NOT NULL CHECK (length(payload_hash)=64), idempotency_key TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL DEFAULT 'prepared' CHECK (state IN ('prepared', 'void', 'dispatching', 'accepted', 'rejected',
                'unknown', 'working', 'partial', 'filled', 'cancelled', 'expired')),
            broker_ref TEXT UNIQUE CHECK (broker_ref IS NULL OR (length(broker_ref)=64 AND broker_ref NOT GLOB '*[^0-9a-f]*')),
            reserved_amount TEXT NOT NULL CHECK ({_decimal("reserved_amount")}),
            reserved_quantity INTEGER NOT NULL DEFAULT 0 CHECK (reserved_quantity >= 0), released_at TEXT,
            filled_quantity TEXT CHECK (filled_quantity IS NULL OR ({_decimal("filled_quantity")})), average_price TEXT,
            typed_text TEXT, consent_expires_at TEXT NOT NULL, confirmed_at TEXT, dispatched_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind),
            CHECK ((role='entry' AND side='buy' AND effect='open' AND order_type IN ('limit', 'market') AND reserved_quantity=0)
                OR (role='exit' AND side='sell' AND effect='close' AND reserved_quantity=quantity)),
            CHECK ((limit_price IS NOT NULL) = (order_type IN ('limit', 'stop_limit'))),
            CHECK ((stop_price IS NOT NULL) = (order_type IN ('stop', 'stop_limit'))),
            CHECK (state IN ('prepared', 'void') OR dispatched_at IS NOT NULL),
            CHECK ((released_at IS NOT NULL) = (state IN {final}))
        )""",
        "CREATE UNIQUE INDEX live_intents_in_flight ON live_order_intents(account) WHERE state='dispatching'",
        f"CREATE INDEX live_intents_open ON live_order_intents(account, state) WHERE state NOT IN {final}",
        "CREATE INDEX live_intents_recent ON live_order_intents(account, created_at)",
        "CREATE INDEX live_intents_batch ON live_order_intents(batch) WHERE batch IS NOT NULL",
        """CREATE TABLE live_order_events (
            id INTEGER PRIMARY KEY, intent TEXT NOT NULL REFERENCES live_order_intents(id),
            from_state TEXT, to_state TEXT NOT NULL, reason TEXT NOT NULL, broker_status TEXT, at TEXT NOT NULL
        )""",
        "CREATE INDEX live_events_intent ON live_order_events(intent, id)",
        abort("live_intent_starts_prepared", "INSERT ON live_order_intents", "new.state<>'prepared' OR new.broker_ref IS NOT NULL",
              "A LIVE order starts as prepared."),
        abort("live_intent_sent_once", "UPDATE OF state ON live_order_intents",
              "new.state='dispatching' AND old.state<>'prepared'", "A LIVE order is sent at most once."),
        abort("live_intent_final", "UPDATE OF state ON live_order_intents", f"old.state IN {final} AND new.state<>old.state",
              "This LIVE order is over."),
        abort("live_intent_terms", f"UPDATE OF {', '.join(terms)} ON live_order_intents",
              " OR ".join(f"new.{name} IS NOT old.{name}" for name in terms), "The terms of a LIVE order never change."),
        abort("live_intent_bound_once", "UPDATE OF broker_ref ON live_order_intents",
              "old.broker_ref IS NOT NULL AND new.broker_ref IS NOT old.broker_ref", "This LIVE order has its broker order."),
        abort("live_intent_fills_only_grow", "UPDATE OF filled_quantity ON live_order_intents",
              "old.filled_quantity IS NOT NULL AND (new.filled_quantity IS NULL "
              "OR CAST(new.filled_quantity AS REAL)<CAST(old.filled_quantity AS REAL))", "A filled quantity never goes back."),
        abort("live_intent_kept", "DELETE ON live_order_intents", "1", "LIVE orders are kept."),
        abort("live_event_kept", "DELETE ON live_order_events", "1", "LIVE order events are kept."),
        abort("live_event_fixed", "UPDATE ON live_order_events", "1", "LIVE order events never change."),
    )
    for statement in statements:
        connection.execute(statement)


def _migrate_primary_v16(connection):
    _live_execution_tables(connection)


def _migrate_bars_v16(connection):
    """LIVE orders live in the primary database only."""


def _live_automation_tables(connection):
    """LIVE automation (Prompt 87 F): runs, their decisions, lots, orders, days, audit trail and the engine's lease.

    Nothing here allows an order: ``live_execution`` checks its code constants, and every order is also a row of
    ``live_order_intents``. No table holds an account balance. ``epoch`` counts what ends an arming (a kill, a switch-off,
    an activation, a restart). Of a lot, ``checked_at`` is the last complete read that fitted it, and ``left_behind`` the
    warning that stays after automation let go of it."""
    def key(prefix):
        size = len(prefix) + 32
        return (f"TEXT PRIMARY KEY NOT NULL CHECK (length(id)={size} AND substr(id,1,{len(prefix)})='{prefix}' "
                f"AND substr(id,{len(prefix) + 1}) NOT GLOB '*[^0-9a-f]*')")

    symbol = "symbol TEXT NOT NULL CHECK (symbol GLOB '[A-Z]*' AND symbol NOT GLOB '*[^A-Z]*')"
    unfinished = "state IN ('opening', 'open', 'closing', 'lost_track')"
    statements = (
        "ALTER TABLE live_execution_state ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0",
        f"""CREATE TABLE live_automation_runs (
            id {key("la_")}, profile TEXT NOT NULL REFERENCES workstation_profiles(id),
            account TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'broker' CHECK (kind='broker'),
            mode TEXT NOT NULL DEFAULT 'observe' CHECK (mode IN ('observe', 'armed')),
            state TEXT NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'paused', 'stopped')), reason TEXT,
            settings TEXT NOT NULL CHECK (json_valid(settings)), settings_hash TEXT NOT NULL CHECK (length(settings_hash)=64),
            armed_at TEXT, armed_until TEXT, armed_hash TEXT CHECK (armed_hash IS NULL OR length(armed_hash)=64),
            since TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            FOREIGN KEY (account, kind) REFERENCES live_accounts(id, kind),
            CHECK ((mode='armed') = (armed_at IS NOT NULL) AND (mode='armed') = (armed_until IS NOT NULL)
                AND (mode='armed') = (armed_hash IS NOT NULL)),
            CHECK (mode='observe' OR state='running')
        )""",
        "CREATE UNIQUE INDEX live_automation_one_run ON live_automation_runs(account) WHERE state<>'stopped'",
        # One completed candle of a ticker is decided once.
        f"""CREATE TABLE live_automation_jobs (
            id INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES live_automation_runs(id), {symbol},
            interval TEXT NOT NULL, candle TEXT NOT NULL, ended_at TEXT NOT NULL,
            mode TEXT NOT NULL CHECK (mode IN ('observe', 'armed')), decision TEXT,
            strategy TEXT, params TEXT CHECK (params IS NULL OR json_valid(params)), evidence TEXT,
            facts TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(facts)),
            planned TEXT CHECK (planned IS NULL OR json_valid(planned)),
            planned_risk TEXT CHECK (planned_risk IS NULL OR ({_decimal("planned_risk")})),
            outcome TEXT NOT NULL DEFAULT 'none' CHECK (outcome IN ('none', 'refused', 'would_order', 'ordered')),
            reason TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE (run, symbol, interval, candle),
            CHECK (outcome NOT IN ('would_order', 'ordered') OR (planned IS NOT NULL AND planned_risk IS NOT NULL))
        )""",
        "CREATE INDEX live_automation_jobs_age ON live_automation_jobs(created_at) WHERE outcome<>'ordered'",
        f"""CREATE TABLE live_automation_signals (
            run TEXT NOT NULL REFERENCES live_automation_runs(id), {symbol},
            candle TEXT NOT NULL, record TEXT NOT NULL CHECK (json_valid(record)), updated_at TEXT NOT NULL,
            PRIMARY KEY (run, symbol)
        )""",
        f"""CREATE TABLE live_automation_lots (
            id {key("ll_")}, run TEXT NOT NULL REFERENCES live_automation_runs(id),
            account TEXT NOT NULL REFERENCES live_accounts(id), {symbol}, interval TEXT NOT NULL, candle TEXT NOT NULL,
            strategy TEXT NOT NULL, params TEXT NOT NULL CHECK (json_valid(params)), evidence TEXT NOT NULL,
            ordered INTEGER NOT NULL CHECK (ordered>0), bought INTEGER NOT NULL DEFAULT 0 CHECK (bought BETWEEN 0 AND ordered),
            remaining INTEGER NOT NULL DEFAULT 0 CHECK (remaining BETWEEN 0 AND bought),
            average_price TEXT, stop_price TEXT NOT NULL,
            exit_profile TEXT NOT NULL CHECK (json_valid(exit_profile)), exit_state TEXT NOT NULL CHECK (json_valid(exit_state)),
            last_bar TEXT,
            state TEXT NOT NULL DEFAULT 'opening'
                CHECK (state IN ('opening', 'open', 'closing', 'closed', 'lost_track', 'handed_over')),
            exit_reason TEXT, note TEXT, left_behind TEXT, checked_at TEXT, session TEXT NOT NULL, opened_at TEXT, closed_at TEXT,
            realized TEXT, fees TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK ((state IN ('closed', 'handed_over')) = (closed_at IS NOT NULL))
        )""",
        f"CREATE UNIQUE INDEX live_automation_one_lot ON live_automation_lots(run) WHERE {unfinished}",
        f"CREATE UNIQUE INDEX live_automation_one_ticker ON live_automation_lots(account, symbol) WHERE {unfinished}",
        "CREATE INDEX live_automation_lots_recent ON live_automation_lots(account, symbol, closed_at)",
        """CREATE TABLE live_automation_orders (
            intent TEXT PRIMARY KEY NOT NULL REFERENCES live_order_intents(id),
            run TEXT NOT NULL REFERENCES live_automation_runs(id), lot TEXT NOT NULL REFERENCES live_automation_lots(id),
            job INTEGER REFERENCES live_automation_jobs(id),
            purpose TEXT NOT NULL CHECK (purpose IN ('entry', 'protect', 'exit')), cancel_requested_at TEXT,
            CHECK ((purpose='entry') = (job IS NOT NULL))
        )""",
        "CREATE UNIQUE INDEX live_automation_one_entry ON live_automation_orders(job) WHERE purpose='entry'",
        "CREATE INDEX live_automation_orders_lot ON live_automation_orders(lot)",
        """CREATE TABLE live_automation_days (
            run TEXT NOT NULL REFERENCES live_automation_runs(id), session TEXT NOT NULL,
            entries INTEGER NOT NULL DEFAULT 0 CHECK (entries>=0), realized TEXT NOT NULL DEFAULT '0',
            losing INTEGER NOT NULL DEFAULT 0 CHECK (losing>=0), stopped TEXT, PRIMARY KEY (run, session)
        )""",
        """CREATE TABLE live_automation_events (
            id INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES live_automation_runs(id),
            lot TEXT REFERENCES live_automation_lots(id), change TEXT NOT NULL, cause TEXT NOT NULL, at TEXT NOT NULL
        )""",
        "CREATE INDEX live_automation_events_run ON live_automation_events(run, id)",
        """CREATE TABLE live_automation_lease (
            id INTEGER PRIMARY KEY CHECK (id=1), holder TEXT NOT NULL, heartbeat TEXT NOT NULL
        )""",
        *(f"CREATE TRIGGER {table}_kept BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, 'LIVE automation records are kept.'); END"
          for table in ("live_automation_runs", "live_automation_lots", "live_automation_orders", "live_automation_events")),
        """CREATE TRIGGER live_automation_events_fixed BEFORE UPDATE ON live_automation_events
           BEGIN SELECT RAISE(ABORT, 'LIVE automation events never change.'); END""",
        """CREATE TRIGGER live_automation_ordered_jobs_kept BEFORE DELETE ON live_automation_jobs WHEN old.outcome='ordered'
           BEGIN SELECT RAISE(ABORT, 'A decision with an order is kept.'); END""",
    )
    for statement in statements:
        connection.execute(statement)


def _migrate_primary_v17(connection):
    _live_automation_tables(connection)


def _migrate_bars_v17(connection):
    """LIVE automation lives in the primary database only."""


def _migrate_primary_v18(connection):
    """The trading hours of a manual paper stock order: without a value it fills at any hour, as every older one did. And an
    index for the LIVE positions that automation handed over and the account still holds (kill switch, list of positions)."""
    _add_column(connection, "paper_orders", "hours", "TEXT CHECK (hours IN ('regular', 'extended', 'all_day'))")
    connection.execute("CREATE INDEX live_automation_handed_over ON live_automation_lots(account) WHERE state='handed_over' AND remaining>0")


def _migrate_bars_v18(connection):
    """Paper orders live in the primary database only."""


PRIMARY_V19_SCHEMA = (
    """CREATE INDEX automation_positions_book_symbol_exposure ON automation_positions(book, symbol)
        WHERE status IN ('pending','open','exiting','error','unresolved_exit')""",
    """CREATE INDEX automation_positions_run_recent_exits ON automation_positions(run, created_at DESC)
        WHERE status IN ('closed','cancelled')""",
    """CREATE TABLE news_articles (
        id INTEGER PRIMARY KEY, provider TEXT NOT NULL, article_uid TEXT NOT NULL,
        published_utc TEXT NOT NULL, fetched_at TEXT NOT NULL, title TEXT NOT NULL,
        summary TEXT, publisher TEXT, url TEXT,
        insights_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(insights_json)),
        raw_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(raw_json))
    )""",
    "CREATE UNIQUE INDEX news_article_identity ON news_articles(provider, article_uid)",
    "CREATE INDEX news_articles_published ON news_articles(published_utc)",
    """CREATE TABLE news_article_tickers (
        article_id INTEGER NOT NULL REFERENCES news_articles(id) ON DELETE CASCADE,
        symbol TEXT NOT NULL CHECK (length(symbol) > 0), sentiment TEXT, sentiment_reasoning TEXT,
        PRIMARY KEY (article_id, symbol)
    )""",
    "CREATE INDEX news_tickers_symbol ON news_article_tickers(symbol, article_id)",
    """CREATE TABLE news_coverage (
        symbol TEXT NOT NULL, fetched_at TEXT NOT NULL, window_start_utc TEXT NOT NULL, window_end_utc TEXT NOT NULL,
        status TEXT NOT NULL CHECK (length(status) > 0), article_count INTEGER NOT NULL CHECK (article_count >= 0), note TEXT,
        PRIMARY KEY (symbol, fetched_at, window_start_utc, window_end_utc), CHECK (window_start_utc <= window_end_utc)
    )""",
    "CREATE INDEX news_coverage_window ON news_coverage(symbol, window_end_utc, window_start_utc)",
    """CREATE TABLE news_verdicts (
        id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, as_of_utc TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (length(verdict) > 0), materiality TEXT NOT NULL,
        action TEXT NOT NULL CHECK (length(action) > 0), tighten_until TEXT, summary TEXT NOT NULL,
        article_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(article_ids_json)),
        provider TEXT, model TEXT, created_at TEXT NOT NULL
    )""",
    "CREATE INDEX news_verdicts_symbol_as_of ON news_verdicts(symbol, as_of_utc)",
    "CREATE VIRTUAL TABLE news_fts USING fts5(title, summary, insights, tickers)",
    """CREATE TRIGGER news_fts_article_insert AFTER INSERT ON news_articles BEGIN
        INSERT INTO news_fts(rowid, title, summary, insights, tickers)
        VALUES (new.id, new.title, new.summary, new.insights_json, '');
    END""",
    """CREATE TRIGGER news_fts_article_update AFTER UPDATE OF id, title, summary, insights_json ON news_articles BEGIN
        UPDATE news_fts SET rowid=new.id, title=new.title, summary=new.summary, insights=new.insights_json
        WHERE rowid=old.id;
    END""",
    """CREATE TRIGGER news_fts_article_delete AFTER DELETE ON news_articles BEGIN
        DELETE FROM news_fts WHERE rowid=old.id;
    END""",
    *(f"""CREATE TRIGGER news_fts_ticker_{event.lower()} AFTER {event} ON news_article_tickers BEGIN
        UPDATE news_fts SET tickers=(SELECT group_concat(symbol, ' ') FROM news_article_tickers WHERE article_id={article_id})
        WHERE rowid={article_id};
    END""" for event, article_id in (("INSERT", "new.article_id"), ("DELETE", "old.article_id"))),
    """CREATE TRIGGER news_fts_ticker_update AFTER UPDATE OF article_id, symbol ON news_article_tickers BEGIN
        UPDATE news_fts SET tickers=(SELECT group_concat(symbol, ' ') FROM news_article_tickers WHERE article_id=old.article_id)
        WHERE rowid=old.article_id;
        UPDATE news_fts SET tickers=(SELECT group_concat(symbol, ' ') FROM news_article_tickers WHERE article_id=new.article_id)
        WHERE rowid=new.article_id;
    END""",
    """CREATE TABLE position_theses (
        position_id TEXT NOT NULL PRIMARY KEY REFERENCES automation_positions(id) ON DELETE CASCADE,
        run TEXT NOT NULL REFERENCES paper_automation_runs(id), symbol TEXT NOT NULL, sleeve TEXT NOT NULL,
        thesis_json TEXT NOT NULL CHECK (json_valid(thesis_json)), min_hold_until TEXT,
        entry_regime TEXT, event_status TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX position_theses_run ON position_theses(run, symbol)",
    """CREATE TABLE arena_experiments (
        id TEXT NOT NULL PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL CHECK (length(status) > 0),
        champion_config_json TEXT NOT NULL CHECK (json_valid(champion_config_json)),
        started_at TEXT, ended_at TEXT, created_at TEXT NOT NULL, note TEXT,
        CHECK (ended_at IS NULL OR (started_at IS NOT NULL AND ended_at >= started_at))
    )""",
    "CREATE INDEX arena_experiments_status ON arena_experiments(status, created_at)",
    """CREATE TABLE arena_runs (
        id TEXT NOT NULL PRIMARY KEY, experiment_id TEXT NOT NULL REFERENCES arena_experiments(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK (role IN ('champion', 'challenger')), label TEXT NOT NULL,
        config_json TEXT NOT NULL CHECK (json_valid(config_json)), initial_cash REAL NOT NULL CHECK (initial_cash >= 0),
        status TEXT NOT NULL CHECK (length(status) > 0), created_at TEXT NOT NULL
    )""",
    "CREATE INDEX arena_runs_experiment ON arena_runs(experiment_id, role)",
    """CREATE TABLE arena_equity_points (
        arena_run_id TEXT NOT NULL REFERENCES arena_runs(id) ON DELETE CASCADE, as_of_utc TEXT NOT NULL,
        equity REAL NOT NULL, cash REAL NOT NULL, positions_value REAL NOT NULL, drawdown_pct REAL NOT NULL,
        open_stop_risk_pct REAL NOT NULL CHECK (open_stop_risk_pct >= 0),
        turnover REAL NOT NULL CHECK (turnover >= 0), api_spend REAL NOT NULL CHECK (api_spend >= 0),
        metrics_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metrics_json)), PRIMARY KEY (arena_run_id, as_of_utc)
    )""",
    """CREATE TABLE guided_plans (
        id TEXT NOT NULL PRIMARY KEY, book TEXT NOT NULL REFERENCES paper_portfolios(id) ON DELETE CASCADE,
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
        tier TEXT NOT NULL CHECK (tier IN ('conservative', 'moderate', 'growth', 'aggressive')),
        targets_json TEXT NOT NULL CHECK (json_valid(targets_json)),
        drift_band_pct REAL NOT NULL CHECK (drift_band_pct >= 0), rebalance_cadence TEXT NOT NULL,
        auto_deploy_cash INTEGER NOT NULL DEFAULT 0 CHECK (auto_deploy_cash IN (0, 1)),
        status TEXT NOT NULL CHECK (length(status) > 0), last_rebalanced_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX guided_plans_book ON guided_plans(book, status)",
    "CREATE INDEX guided_plans_profile ON guided_plans(profile_id, status)",
    """CREATE TABLE guided_rebalance_proposals (
        id TEXT NOT NULL PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES guided_plans(id) ON DELETE CASCADE,
        book TEXT NOT NULL REFERENCES paper_portfolios(id) ON DELETE CASCADE, as_of_utc TEXT NOT NULL,
        trigger_reason TEXT NOT NULL, trades_json TEXT NOT NULL CHECK (json_valid(trades_json)),
        drift_json TEXT NOT NULL CHECK (json_valid(drift_json)), status TEXT NOT NULL CHECK (length(status) > 0),
        created_at TEXT NOT NULL, executed_at TEXT
    )""",
    "CREATE INDEX guided_proposals_plan ON guided_rebalance_proposals(plan_id, as_of_utc)",
    "CREATE INDEX guided_proposals_book ON guided_rebalance_proposals(book, status, as_of_utc)",
    """CREATE TABLE distributions (
        id TEXT NOT NULL PRIMARY KEY, book TEXT NOT NULL REFERENCES paper_portfolios(id) ON DELETE CASCADE,
        symbol TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('dividend', 'interest', 'yield')),
        ex_date TEXT, pay_date TEXT NOT NULL, amount_per_share REAL NOT NULL CHECK (amount_per_share >= 0),
        shares REAL NOT NULL CHECK (shares >= 0), total_amount REAL NOT NULL CHECK (total_amount >= 0),
        credited_at TEXT, UNIQUE (book, symbol, kind, pay_date)
    )""",
    "CREATE INDEX distributions_book_pay_date ON distributions(book, pay_date)",
)


def _v19_table_schema(connection, table):
    rows = connection.execute("SELECT type, sql FROM sqlite_schema WHERE tbl_name=? AND sql IS NOT NULL "
                              "ORDER BY type='table' DESC, type, name", (table,)).fetchall()
    return rows[0][1], [sql for _, sql in rows[1:]]


def _v19_replace(table, connection, before, after):
    schema, dependents = _v19_table_schema(connection, table)
    _, definition = schema.split("(", 1)
    if before not in definition:
        raise RuntimeError(f"Unexpected v18 constraint in {table}.")
    replacement = f"{table}_v19"
    connection.execute(f"CREATE TABLE {replacement} ({definition.replace(before, after, 1)}")
    columns = ", ".join(row[1] for row in connection.execute(f"PRAGMA table_info({table})"))
    connection.execute(f"INSERT INTO {replacement}(rowid, {columns}) SELECT rowid, * FROM {table}")
    connection.execute(f"DROP TABLE {table}")
    connection.execute(f"ALTER TABLE {replacement} RENAME TO {table}")
    for sql in dependents:
        connection.execute(sql)


def _migrate_primary_v19(connection):
    horizons = "'scalp', 'intraday', 'swing'"
    extended = f"{horizons}, 'multi_sleeve', 'guided'"
    for table in ("automation_run_settings", "strategy_scorecards"):
        _v19_replace(table, connection, horizons, extended)
    _add_column(connection, "automation_run_settings", "mode",
                "TEXT NOT NULL DEFAULT 'legacy' CHECK (mode IN ('active', 'guided', 'legacy'))")

    # scanner_exit_targets is the only v18 child of the three rebuilt tables. Move it out of the way before
    # dropping its parent so ON DELETE CASCADE cannot discard its rows while foreign_keys stays enabled.
    child, dependents = _v19_table_schema(connection, "scanner_exit_targets")
    connection.execute("CREATE TEMP TABLE scanner_exit_targets_v19 AS SELECT rowid, * FROM scanner_exit_targets")
    connection.execute("DROP TABLE scanner_exit_targets")
    states = "'pending', 'open', 'exiting', 'closed', 'cancelled', 'error'"
    _v19_replace("automation_positions", connection, states, f"{states}, 'unresolved_exit'")
    connection.execute(child)
    connection.execute("INSERT INTO scanner_exit_targets(rowid, job, position) SELECT * FROM scanner_exit_targets_v19")
    connection.execute("DROP TABLE scanner_exit_targets_v19")
    for sql in dependents:
        connection.execute(sql)
    _add_column(connection, "live_execution_state", "kill_mode", "TEXT NOT NULL DEFAULT 'halt_all' "
                "CHECK (kill_mode IN ('halt_all', 'kill_new_risk'))")
    for statement in PRIMARY_V19_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v19(connection):
    """News, portfolio plans and automation controls live in the primary database only."""


# Version 20 (Prompt 95 review): a paper sell sent by the chart's Close keeps its "never sell shares automation manages"
# protection on the order, so the fill checks it again in the same transaction (an earlier sell may have filled first).
def _migrate_primary_v20(connection):
    _add_column(connection, "paper_orders", "keep_automation",
                "INTEGER NOT NULL DEFAULT 0 CHECK (keep_automation IN (0, 1))")


def _migrate_bars_v20(connection):
    """Paper orders live in the primary database only."""


# Version 21 (Prompt 96): the performance journal reads day rows by session (digest, review) and a profile's portfolios
# by profile; both were full table scans.
def _migrate_primary_v21(connection):
    connection.execute("CREATE INDEX IF NOT EXISTS standing_days_by_session ON standing_run_days(session, run)")
    connection.execute("CREATE INDEX IF NOT EXISTS paper_portfolios_profile ON paper_portfolios(profile_id)")


def _migrate_bars_v21(connection):
    """Day rows and portfolios live in the primary database only."""


# Version 22 (Prompts 98 & 100): Causal Automation Testing Lab (sim_*) and Multi-Asset PAPER platform (ma_*).
# Strictly additive: existing equities/options ledgers and LIVE tables are untouched.
PRIMARY_V22_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sim_experiments (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
        name TEXT NOT NULL,
        mode TEXT NOT NULL,
        granularity TEXT NOT NULL CHECK (granularity IN ('single_day', 'multi_day', 'walk_forward')),
        interval TEXT NOT NULL CHECK (interval IN ('1m', '5m', '15m', '30m', '1h', '1d')),
        ai_mode TEXT NOT NULL DEFAULT 'none' CHECK (ai_mode IN ('none', 'ai', 'paired_ab')),
        blind_dates INTEGER NOT NULL DEFAULT 1 CHECK (blind_dates IN (0, 1)),
        ai_budget_usd REAL NOT NULL DEFAULT 1.0 CHECK (ai_budget_usd >= 0),
        ai_spent_usd REAL NOT NULL DEFAULT 0.0 CHECK (ai_spent_usd >= 0),
        workers INTEGER NOT NULL DEFAULT 4 CHECK (workers >= 1),
        config_json TEXT NOT NULL CHECK (json_valid(config_json)),
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'cancelled', 'failed')),
        progress_done INTEGER NOT NULL DEFAULT 0 CHECK (progress_done >= 0),
        progress_total INTEGER NOT NULL DEFAULT 0 CHECK (progress_total >= 0),
        summary_json TEXT CHECK (summary_json IS NULL OR json_valid(summary_json)),
        error TEXT,
        created_at TEXT NOT NULL,
        finished_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS sim_experiments_profile
       ON sim_experiments(profile_id, created_at DESC)""",
    """CREATE TABLE IF NOT EXISTS sim_runs (
        id TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL REFERENCES sim_experiments(id) ON DELETE CASCADE,
        variant TEXT NOT NULL,
        ai_enabled INTEGER NOT NULL DEFAULT 0 CHECK (ai_enabled IN (0, 1)),
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        symbols_json TEXT NOT NULL CHECK (json_valid(symbols_json)),
        starting_equity REAL NOT NULL,
        ending_equity REAL NOT NULL,
        net_pnl REAL NOT NULL,
        return_pct REAL NOT NULL,
        spy_return_pct REAL,
        alpha_pct REAL,
        win_rate REAL,
        profit_factor REAL,
        expectancy_r REAL,
        max_drawdown_pct REAL,
        sharpe REAL,
        sortino REAL,
        cost_drag_pct REAL,
        avg_mfe_r REAL,
        avg_mae_r REAL,
        total_trades INTEGER NOT NULL DEFAULT 0,
        trimmed_trades INTEGER NOT NULL DEFAULT 0,
        ai_vetoes INTEGER NOT NULL DEFAULT 0,
        ai_veto_accuracy REAL,
        metrics_json TEXT NOT NULL CHECK (json_valid(metrics_json)),
        curve_json TEXT NOT NULL CHECK (json_valid(curve_json))
    )""",
    """CREATE INDEX IF NOT EXISTS sim_runs_experiment ON sim_runs(experiment_id, start_date, variant)""",
    """CREATE TABLE IF NOT EXISTS sim_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES sim_runs(id) ON DELETE CASCADE,
        symbol TEXT NOT NULL,
        instrument TEXT NOT NULL DEFAULT 'stock',
        playbook TEXT,
        side TEXT NOT NULL CHECK (side IN ('long', 'short')),
        entry_time TEXT NOT NULL,
        exit_time TEXT NOT NULL,
        entry_price REAL NOT NULL,
        exit_price REAL NOT NULL,
        quantity REAL NOT NULL,
        is_trim INTEGER NOT NULL DEFAULT 0 CHECK (is_trim IN (0, 1)),
        trim_level INTEGER NOT NULL DEFAULT 0,
        realized_pnl REAL NOT NULL,
        r_multiple REAL,
        mfe_r REAL,
        mae_r REAL,
        exit_reason TEXT NOT NULL,
        ai_verdict TEXT,
        ai_reason TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS sim_trades_run ON sim_trades(run_id, id)""",
    """CREATE TABLE IF NOT EXISTS sim_ai_cache (
        cache_key TEXT PRIMARY KEY,
        task TEXT NOT NULL,
        provider TEXT NOT NULL,
        model TEXT,
        response_json TEXT NOT NULL CHECK (json_valid(response_json)),
        est_cost_usd REAL NOT NULL DEFAULT 0.0,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ma_accounts (
        id TEXT PRIMARY KEY CHECK (id LIKE 'ma_%'),
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        account_kind TEXT NOT NULL DEFAULT 'local_paper' CHECK (account_kind IN ('local_paper', 'sandbox_linked')),
        venue TEXT NOT NULL DEFAULT 'local',
        name TEXT NOT NULL,
        symbol TEXT NOT NULL DEFAULT '◈',
        base_currency TEXT NOT NULL DEFAULT 'USD',
        starting_cash TEXT NOT NULL,
        cash TEXT NOT NULL,
        reserved_margin TEXT NOT NULL DEFAULT '0',
        realized_pnl TEXT NOT NULL DEFAULT '0',
        leverage_limit TEXT NOT NULL DEFAULT '1',
        archived_at TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS ma_accounts_profile ON ma_accounts(profile_id, asset_class, archived_at)""",
    """CREATE TABLE IF NOT EXISTS ma_contributions (
        account_id TEXT NOT NULL REFERENCES ma_accounts(id) ON DELETE CASCADE,
        request_id TEXT NOT NULL,
        amount TEXT NOT NULL,
        added_at TEXT NOT NULL,
        PRIMARY KEY (account_id, request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS ma_instruments (
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        symbol TEXT NOT NULL,
        display_name TEXT NOT NULL,
        venue TEXT NOT NULL,
        quote_currency TEXT NOT NULL DEFAULT 'USD',
        base_currency TEXT NOT NULL DEFAULT '',
        tick_size TEXT NOT NULL DEFAULT '0.01',
        qty_step TEXT NOT NULL DEFAULT '1',
        multiplier TEXT NOT NULL DEFAULT '1',
        initial_margin TEXT NOT NULL DEFAULT '0',
        maintenance_margin TEXT NOT NULL DEFAULT '0',
        fee_bps TEXT NOT NULL DEFAULT '0',
        calendar_id TEXT NOT NULL DEFAULT '24/7',
        expiry_at TEXT,
        roll_symbol TEXT,
        event_meta_json TEXT CHECK (event_meta_json IS NULL OR json_valid(event_meta_json)),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (asset_class, symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS ma_quotes (
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        symbol TEXT NOT NULL,
        bid REAL,
        ask REAL,
        bid_size REAL,
        ask_size REAL,
        last REAL,
        mark REAL,
        quote_time_ms INTEGER NOT NULL,
        recv_ts_ms INTEGER NOT NULL,
        source TEXT NOT NULL,
        delayed INTEGER NOT NULL DEFAULT 0 CHECK (delayed IN (0, 1)),
        indicative INTEGER NOT NULL DEFAULT 0 CHECK (indicative IN (0, 1)),
        extra_json TEXT CHECK (extra_json IS NULL OR json_valid(extra_json)),
        PRIMARY KEY (asset_class, symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS ma_bars (
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        symbol TEXT NOT NULL,
        interval TEXT NOT NULL CHECK (interval IN ('1m', '5m', '15m', '1h', '1d')),
        bar_start TEXT NOT NULL,
        open REAL NOT NULL,
        high REAL NOT NULL,
        low REAL NOT NULL,
        close REAL NOT NULL,
        volume REAL,
        source TEXT NOT NULL,
        ended INTEGER NOT NULL DEFAULT 1 CHECK (ended IN (0, 1)),
        PRIMARY KEY (asset_class, symbol, interval, bar_start)
    )""",
    """CREATE TABLE IF NOT EXISTS ma_positions (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES ma_accounts(id) ON DELETE CASCADE,
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        symbol TEXT NOT NULL,
        side TEXT NOT NULL CHECK (side IN ('long', 'short', 'yes', 'no')),
        quantity TEXT NOT NULL,
        initial_quantity TEXT NOT NULL,
        avg_entry TEXT NOT NULL,
        cost_basis TEXT NOT NULL,
        margin_used TEXT NOT NULL DEFAULT '0',
        multiplier TEXT NOT NULL DEFAULT '1',
        realized_pnl TEXT NOT NULL DEFAULT '0',
        status TEXT NOT NULL CHECK (status IN ('open', 'closed', 'settled', 'liquidated')),
        source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'automation')),
        run_id TEXT,
        playbook TEXT,
        stop_price TEXT,
        target_price TEXT,
        trail_dist TEXT,
        high_water TEXT,
        scaled_levels_done INTEGER NOT NULL DEFAULT 0,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        close_reason TEXT,
        meta_json TEXT CHECK (meta_json IS NULL OR json_valid(meta_json))
    )""",
    """CREATE INDEX IF NOT EXISTS ma_positions_account_status ON ma_positions(account_id, status, opened_at DESC)""",
    """CREATE INDEX IF NOT EXISTS ma_positions_status_idx ON ma_positions(status)""",
    """CREATE TABLE IF NOT EXISTS ma_orders (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES ma_accounts(id) ON DELETE CASCADE,
        request_id TEXT NOT NULL,
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        symbol TEXT NOT NULL,
        side TEXT NOT NULL CHECK (side IN ('buy', 'sell', 'buy_yes', 'buy_no', 'sell_yes', 'sell_no')),
        position_effect TEXT NOT NULL DEFAULT 'auto' CHECK (position_effect IN ('open', 'close', 'reduce', 'auto')),
        order_type TEXT NOT NULL DEFAULT 'market' CHECK (order_type IN ('market', 'limit', 'stop', 'stop_limit')),
        quantity TEXT NOT NULL,
        filled_qty TEXT NOT NULL DEFAULT '0',
        limit_price TEXT,
        stop_price TEXT,
        fill_price TEXT,
        fee_paid TEXT NOT NULL DEFAULT '0',
        slippage_bps TEXT NOT NULL DEFAULT '0',
        status TEXT NOT NULL CHECK (status IN ('pending', 'working', 'filled', 'cancelled', 'rejected', 'expired')),
        reason TEXT,
        source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'automation')),
        run_id TEXT,
        position_id TEXT,
        submitted_at TEXT NOT NULL,
        filled_at TEXT,
        cancelled_at TEXT,
        UNIQUE (account_id, request_id)
    )""",
    """CREATE INDEX IF NOT EXISTS ma_orders_account_status ON ma_orders(account_id, status, submitted_at DESC)""",
    """CREATE INDEX IF NOT EXISTS ma_orders_status_idx ON ma_orders(status)""",
    """CREATE INDEX IF NOT EXISTS ma_orders_account_submitted ON ma_orders(account_id, submitted_at DESC)""",
    """CREATE TABLE IF NOT EXISTS ma_automation_runs (
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES ma_accounts(id) ON DELETE CASCADE,
        asset_class TEXT NOT NULL CHECK (asset_class IN ('crypto', 'events', 'futures', 'forex', 'fixed_income')),
        strategy TEXT NOT NULL,
        interval TEXT NOT NULL CHECK (interval IN ('1m', '5m', '15m', '1h', '1d')),
        risk_level TEXT NOT NULL DEFAULT 'balanced' CHECK (risk_level IN ('conservative', 'balanced', 'aggressive')),
        symbols_json TEXT NOT NULL CHECK (json_valid(symbols_json)),
        config_json TEXT NOT NULL CHECK (json_valid(config_json)),
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        paused_at TEXT,
        started_at TEXT NOT NULL,
        stopped_at TEXT,
        last_tick_at TEXT,
        daily_loss_latched_date TEXT
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_ma_run
       ON ma_automation_runs(account_id) WHERE enabled = 1""",
    """CREATE TABLE IF NOT EXISTS ma_automation_decisions (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES ma_automation_runs(id) ON DELETE CASCADE,
        account_id TEXT NOT NULL REFERENCES ma_accounts(id) ON DELETE CASCADE,
        asset_class TEXT NOT NULL,
        symbol TEXT NOT NULL,
        bar_start TEXT NOT NULL,
        action TEXT NOT NULL,
        reason_code TEXT NOT NULL,
        reason_text TEXT NOT NULL,
        tier2_provider TEXT,
        tier2_verdict_json TEXT CHECK (tier2_verdict_json IS NULL OR json_valid(tier2_verdict_json)),
        order_id TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (run_id, symbol, bar_start)
    )""",
    """CREATE INDEX IF NOT EXISTS ma_decisions_run ON ma_automation_decisions(run_id, created_at DESC)""",
    """CREATE TABLE IF NOT EXISTS ma_equity_snapshots (
        account_id TEXT NOT NULL REFERENCES ma_accounts(id) ON DELETE CASCADE,
        session_date TEXT NOT NULL,
        equity TEXT NOT NULL,
        cash TEXT NOT NULL,
        unrealized_pnl TEXT NOT NULL,
        realized_pnl TEXT NOT NULL,
        margin_used TEXT NOT NULL DEFAULT '0',
        open_positions INTEGER NOT NULL DEFAULT 0,
        captured_at TEXT NOT NULL,
        PRIMARY KEY (account_id, session_date)
    )""",
    """CREATE TABLE IF NOT EXISTS ma_macro_series (
        series_id TEXT NOT NULL,
        obs_date TEXT NOT NULL,
        value TEXT NOT NULL,
        source TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (series_id, obs_date)
    )""",
)


def _migrate_primary_v22(connection):
    for statement in PRIMARY_V22_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v22(connection):
    """Causal lab runs and multi-asset tables live in the primary database only."""


# Version 23 (Prompt 101): distributions and splits per source. Additive only. Rows are never edited or deleted: a
# correction or withdrawal closes the old row (superseded_at), so every earlier value stays readable. Coverage says for
# which dates a source answered, which is what separates "no distribution" from "not known".
PRIMARY_V23_ACTIONS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS corp_action_fetches (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL CHECK (source IN ('issuer', 'csv', 'webull', 'massive')),
        dataset TEXT NOT NULL,
        profile_id TEXT,
        origin TEXT NOT NULL,
        sha256 TEXT,
        published_at TEXT,
        started_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ok', 'partial', 'error', 'throttled', 'not_entitled', 'withdrawn')),
        detail TEXT NOT NULL DEFAULT '',
        added INTEGER NOT NULL DEFAULT 0,
        corrected INTEGER NOT NULL DEFAULT 0,
        withdrawn INTEGER NOT NULL DEFAULT 0,
        CHECK ((source = 'csv') = (profile_id IS NOT NULL))
    )""",
    """CREATE INDEX IF NOT EXISTS corp_action_fetches_latest
       ON corp_action_fetches(source, dataset, started_at DESC)""",
    """CREATE TABLE IF NOT EXISTS corp_action_events (
        id INTEGER PRIMARY KEY,
        symbol TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('distribution', 'split')),
        ex_date TEXT NOT NULL CHECK (length(ex_date) = 10),
        source TEXT NOT NULL CHECK (source IN ('issuer', 'csv', 'webull', 'massive')),
        profile_id TEXT,        -- the owner of an imported row; NULL for the shared public sources
        cash REAL CHECK (cash IS NULL OR cash > 0),
        currency TEXT,
        split_from REAL CHECK (split_from IS NULL OR split_from > 0),
        split_to REAL CHECK (split_to IS NULL OR split_to > 0),
        pay_date TEXT, record_date TEXT, declared_at TEXT,
        basis TEXT NOT NULL DEFAULT 'as_paid' CHECK (basis IN ('as_paid', 'unverified')),
        note TEXT,
        fetch_id TEXT NOT NULL REFERENCES corp_action_fetches(id),
        first_seen_at TEXT NOT NULL,
        superseded_at TEXT,
        superseded_by TEXT REFERENCES corp_action_fetches(id),
        CHECK ((source = 'csv') = (profile_id IS NOT NULL)),
        CHECK ((kind = 'distribution') = (cash IS NOT NULL AND currency IS NOT NULL)),
        CHECK ((kind = 'split') = (split_from IS NOT NULL AND split_to IS NOT NULL))
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS corp_action_events_active
       ON corp_action_events(symbol, kind, ex_date, source, ifnull(profile_id, '')) WHERE superseded_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS corp_action_events_symbol ON corp_action_events(symbol, ex_date, id)""",
    """CREATE INDEX IF NOT EXISTS corp_action_events_fetch ON corp_action_events(fetch_id)""",
    """CREATE TABLE IF NOT EXISTS corp_action_coverage (
        symbol TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('distribution', 'split')),
        source TEXT NOT NULL CHECK (source IN ('issuer', 'csv', 'webull', 'massive')),
        fetch_id TEXT NOT NULL REFERENCES corp_action_fetches(id),
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL CHECK (end_date >= start_date),
        entitlement TEXT NOT NULL,
        verified_at TEXT NOT NULL,
        profile_id TEXT,
        CHECK ((source = 'csv') = (profile_id IS NOT NULL)),
        PRIMARY KEY (symbol, kind, source, fetch_id, start_date)
    ) WITHOUT ROWID""",
    # The nightly request allowance is spent here before a request is sent, so restarts and retries count.
    """CREATE TABLE IF NOT EXISTS corp_action_budget (
        provider TEXT NOT NULL,
        night TEXT NOT NULL,
        used INTEGER NOT NULL DEFAULT 0 CHECK (used BETWEEN 0 AND 2),
        closed TEXT,
        PRIMARY KEY (provider, night)
    ) WITHOUT ROWID""",
)


PRIMARY_V23_OPTIONS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS option_history_datasets (
        id TEXT PRIMARY KEY,
        profile_id TEXT REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        source TEXT NOT NULL CHECK (source IN ('schwab', 'import')),
        name TEXT NOT NULL, vendor TEXT NOT NULL, license_ref TEXT NOT NULL DEFAULT '',
        quote_rows INTEGER NOT NULL DEFAULT 0 CHECK (quote_rows >= 0),
        created_at TEXT NOT NULL,
        CHECK ((source = 'schwab') = (profile_id IS NULL))
    )""",
    """INSERT OR IGNORE INTO option_history_datasets (id, profile_id, source, name, vendor, created_at)
       VALUES ('schwab', NULL, 'schwab', 'Schwab snapshots', 'Charles Schwab', '')""",
    """CREATE INDEX IF NOT EXISTS option_history_datasets_profile ON option_history_datasets(profile_id)""",
    """CREATE TABLE IF NOT EXISTS option_history_contracts (
        id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, underlying TEXT NOT NULL, expiry TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('CALL', 'PUT')), strike REAL NOT NULL CHECK (strike > 0),
        track_until_ms INTEGER
    )""",
    """CREATE INDEX IF NOT EXISTS option_history_tracked
       ON option_history_contracts(underlying, track_until_ms) WHERE track_until_ms IS NOT NULL""",
    """CREATE TABLE IF NOT EXISTS option_history_snapshots (
        id INTEGER PRIMARY KEY,
        dataset_id TEXT NOT NULL REFERENCES option_history_datasets(id) ON DELETE CASCADE,
        underlying TEXT NOT NULL, session TEXT NOT NULL,
        slot_ms INTEGER NOT NULL CHECK (slot_ms > 0), captured_ms INTEGER NOT NULL CHECK (captured_ms >= slot_ms),
        spot REAL NOT NULL CHECK (spot > 0), spot_bid REAL, spot_ask REAL, spot_time_ms INTEGER NOT NULL,
        quotes INTEGER NOT NULL DEFAULT 0, tracked INTEGER NOT NULL DEFAULT 0, tracked_missing INTEGER NOT NULL DEFAULT 0,
        dropped INTEGER NOT NULL DEFAULT 0,
        UNIQUE (dataset_id, underlying, slot_ms)
    )""",
    """CREATE TABLE IF NOT EXISTS option_history_quotes (
        snapshot_id INTEGER NOT NULL REFERENCES option_history_snapshots(id) ON DELETE CASCADE,
        contract_id INTEGER NOT NULL REFERENCES option_history_contracts(id),
        bid REAL NOT NULL CHECK (bid >= 0), ask REAL NOT NULL CHECK (ask >= 0), bid_size REAL, ask_size REAL, last REAL,
        volume INTEGER, open_interest INTEGER, iv REAL, delta REAL, gamma REAL, theta REAL, vega REAL,
        quote_time_ms INTEGER NOT NULL, recv_ts_ms INTEGER NOT NULL,
        PRIMARY KEY (snapshot_id, contract_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS option_history_gaps (
        session TEXT NOT NULL, underlying TEXT NOT NULL, reason TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 1, last_ms INTEGER NOT NULL,
        PRIMARY KEY (session, underlying, reason)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS option_history_state (
        id INTEGER PRIMARY KEY CHECK (id = 1), status TEXT NOT NULL, last_attempt_ms INTEGER, last_success_ms INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS option_history_replays (
        id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES workstation_profiles(id) ON DELETE CASCADE,
        name TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
        request_json TEXT NOT NULL CHECK (json_valid(request_json)),
        result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
        error TEXT, created_at TEXT NOT NULL, finished_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS option_history_replays_profile ON option_history_replays(profile_id, created_at DESC)""",
)


# The app cannot promote an ad-hoc Lab run. Only the fixed research batch
# records a frozen manifest. Keep its search count even if a Lab run is deleted.
PRIMARY_V23_RESEARCH_SCHEMA = (
    """CREATE TABLE spy_forward (
        experiment_id TEXT PRIMARY KEY REFERENCES arena_experiments(id),
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
        fingerprint TEXT NOT NULL
    )""",
    "CREATE INDEX spy_forward_profile ON spy_forward(profile_id)",
    """CREATE TABLE spy_daily (
        experiment_id TEXT NOT NULL REFERENCES spy_forward(experiment_id),
        session TEXT NOT NULL,
        payload TEXT NOT NULL CHECK(json_valid(payload)),
        PRIMARY KEY(experiment_id,session)
    )""",
    "CREATE INDEX spy_daily_session ON spy_daily(session)",
    """CREATE TABLE spy_trials (
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
        batch TEXT NOT NULL,
        variant TEXT NOT NULL,
        scenario TEXT NOT NULL,
        frozen_at TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        spec TEXT NOT NULL CHECK (json_valid(spec)),
        run_id TEXT REFERENCES sim_runs(id) ON DELETE SET NULL,
        results TEXT CHECK (results IS NULL OR json_valid(results)),
        UNIQUE(batch, scenario, variant)
    )""",
    "CREATE INDEX spy_trials_profile ON spy_trials(profile_id, frozen_at DESC)",
    "CREATE INDEX spy_trials_run ON spy_trials(run_id)",
)


PRIMARY_V23_ARENA_SCHEMA = (
    # v19 experiments have no proven owner. Keep the rows, never guess an account.
    "ALTER TABLE arena_experiments ADD COLUMN profile_id TEXT REFERENCES workstation_profiles(id)",
    "CREATE INDEX arena_owner ON arena_experiments(profile_id, created_at DESC)",
    """CREATE TABLE arena_comparisons (
        experiment_id TEXT PRIMARY KEY NOT NULL REFERENCES arena_experiments(id) ON DELETE CASCADE,
        signature TEXT NOT NULL, version TEXT NOT NULL, symbols_json TEXT NOT NULL CHECK(json_valid(symbols_json)),
        health TEXT NOT NULL, checked_at TEXT, detail TEXT,
        progress_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(progress_json))
    )""",
    """CREATE TABLE arena_session_closes (
        experiment_id TEXT NOT NULL REFERENCES arena_comparisons(experiment_id) ON DELETE CASCADE,
        session TEXT NOT NULL, spy_open REAL NOT NULL CHECK(spy_open>0), spy_close REAL NOT NULL CHECK(spy_close>0),
        dividend REAL NOT NULL CHECK(dividend>=0), split REAL NOT NULL CHECK(split>0),
        actions_hash TEXT NOT NULL, action_errors_json TEXT NOT NULL CHECK(json_valid(action_errors_json)),
        books_json TEXT NOT NULL CHECK(json_valid(books_json)), errors_json TEXT NOT NULL CHECK(json_valid(errors_json)),
        PRIMARY KEY(experiment_id, session)
    )""",
    "CREATE INDEX arena_pending_actions ON arena_session_closes(experiment_id, session) WHERE action_errors_json <> '[]'",
)


def _migrate_primary_v23(connection):
    for statement in PRIMARY_V23_ACTIONS_SCHEMA + PRIMARY_V23_ARENA_SCHEMA + PRIMARY_V23_OPTIONS_SCHEMA + PRIMARY_V23_RESEARCH_SCHEMA:
        connection.execute(statement)


def _migrate_bars_v23(connection):
    """Corporate actions live in the primary database only."""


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
    10: _migrate_primary_v10,
    11: _migrate_primary_v11,
    12: _migrate_primary_v12,
    13: _migrate_primary_v13,
    14: _migrate_primary_v14,
    15: _migrate_primary_v15,
    16: _migrate_primary_v16,
    17: _migrate_primary_v17,
    18: _migrate_primary_v18,
    19: _migrate_primary_v19,
    20: _migrate_primary_v20,
    21: _migrate_primary_v21,
    22: _migrate_primary_v22,
    23: _migrate_primary_v23,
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
    10: _migrate_bars_v10,
    11: _migrate_bars_v11,
    12: _migrate_bars_v12,
    13: _migrate_bars_v13,
    14: _migrate_bars_v14,
    15: _migrate_bars_v15,
    16: _migrate_bars_v16,
    17: _migrate_bars_v17,
    18: _migrate_bars_v18,
    19: _migrate_bars_v19,
    20: _migrate_bars_v20,
    21: _migrate_bars_v21,
    22: _migrate_bars_v22,
    23: _migrate_bars_v23,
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


# Idempotent repairs for databases already stamped at SCHEMA_VERSION before a statement joined that version's
# migration (Prompt 87, R1 G14: early v13 databases lack the realized-P&L predecessor index). (index, DDL) pairs.
STAMPED_REPAIRS = {
    PRIMARY: (
        ("paper_pnl_account_id", "paper_pnl", "CREATE INDEX IF NOT EXISTS paper_pnl_account_id ON paper_pnl(account_id, id)"),
        ("ma_positions_status_idx", "ma_positions", "CREATE INDEX IF NOT EXISTS ma_positions_status_idx ON ma_positions(status)"),
        ("ma_orders_status_idx", "ma_orders", "CREATE INDEX IF NOT EXISTS ma_orders_status_idx ON ma_orders(status)"),
        ("ma_orders_account_submitted", "ma_orders", "CREATE INDEX IF NOT EXISTS ma_orders_account_submitted ON ma_orders(account_id, submitted_at DESC)"),
    ),
    BARS: (),
}


def _repairs_needed(connection, kind):
    return [
        ddl for name, table, ddl in STAMPED_REPAIRS[kind]
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        and not connection.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
    ]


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
            if current == SCHEMA_VERSION and not _repairs_needed(connection, kind):
                connection.commit()
                return
            connection.rollback()
            if current < SCHEMA_VERSION:
                # This reads every child row, so it never runs under the write lock. The upgrade itself keeps foreign keys
                # enforced; a future step that turns them off to rebuild a table must check that table again.
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise RuntimeError(f"SQLite foreign key check failed: {violations[:3]}")
            connection.execute("BEGIN IMMEDIATE")
            current, metadata = _schema_state(connection)
            _validate_schema_state(current, metadata, kind)
            if current == SCHEMA_VERSION:
                for ddl in _repairs_needed(connection, kind):
                    connection.execute(ddl)
                connection.commit()
                return
            for version in range(current + 1, SCHEMA_VERSION + 1):
                migrations[version](connection)
                connection.execute(f"PRAGMA user_version = {version}")
            if current:     # an early v13 file also gets its stamped repair during the upgrade, not one start later
                for ddl in _repairs_needed(connection, kind):
                    connection.execute(ddl)
            if metadata is None:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS schema_metadata (
                        kind TEXT PRIMARY KEY, version INTEGER NOT NULL
                    )"""
                )
                connection.execute("INSERT INTO schema_metadata VALUES (?, ?)", (kind, SCHEMA_VERSION))
            else:
                connection.execute("UPDATE schema_metadata SET version = ?", (SCHEMA_VERSION,))
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
