from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from backend import database
from backend.database import BARS, SCHEMA_VERSION, migrate_database
from backend.observations import initialize_database
from backend.workspace import DEFAULT_PROFILE_ID, initialize_workspace

try:
    import pytest
except ImportError:  # pragma: no cover - unittest-only environments
    pytest = None


def _mark(name):
    return getattr(pytest.mark, name) if pytest is not None else (lambda obj: obj)


class DatabaseMigrationTests(unittest.TestCase):
    def test_fresh_and_older_upgrades_have_same_current_schema(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            for kind, version in ((database.PRIMARY, 9), (database.PRIMARY, 12), (database.PRIMARY, 13),
                                  (database.PRIMARY, 14), (database.PRIMARY, 15), (database.PRIMARY, 16),
                                  (database.PRIMARY, 17), (database.PRIMARY, 18),
                                  (BARS, 9), (BARS, 12), (BARS, 13), (BARS, 14), (BARS, 15), (BARS, 16), (BARS, 17), (BARS, 18)):
                with self.subTest(kind=kind, version=version):
                    fresh = root / f"{kind}-{version}-fresh.sqlite3"
                    upgrade = root / f"{kind}-{version}-upgrade.sqlite3"
                    migrate_database(fresh, kind)
                    with patch.object(database, "SCHEMA_VERSION", version):
                        migrate_database(upgrade, kind)
                    with closing(sqlite3.connect(upgrade)) as connection, connection:
                        self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (version,))
                        if kind == database.PRIMARY:
                            connection.execute("UPDATE paper_accounts SET cash='3210' WHERE id='live'")
                    migrate_database(upgrade, kind)
                    with closing(sqlite3.connect(fresh)) as expected, closing(sqlite3.connect(upgrade)) as actual:
                        self.assertEqual(actual.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
                        self.assertEqual(actual.execute("SELECT version FROM schema_metadata").fetchone(), (SCHEMA_VERSION,))
                        self.assertEqual(actual.execute("PRAGMA quick_check").fetchone(), ("ok",))
                        self.assertFalse(actual.execute("PRAGMA foreign_key_check").fetchall())
                        schema = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
                        self.assertEqual(actual.execute(schema).fetchall(), expected.execute(schema).fetchall())
                        if kind == database.PRIMARY:
                            self.assertEqual(actual.execute("SELECT cash FROM paper_accounts WHERE id='live'")
                                             .fetchone(), ("3210",))
                            tables = {row[0] for row in actual.execute("SELECT name FROM sqlite_master")}
                            self.assertTrue({"ai_provider_settings", "scanner_exit_targets", "strategy_selections",
                                             "automation_run_events", "automation_recovery_context", "standing_run_days",
                                             "standing_versions", "standing_exit_fills", "import_batches",
                                             "portfolio_adjustments", "paper_orders_account_id"} <= tables)

    def test_primary_migration_uses_wal_seeds_and_foreign_keys(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "primary.sqlite3"
            initialize_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertFalse(connection.execute("PRAGMA foreign_key_check").fetchall())
                tables = {row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
                self.assertTrue({
                    "observations", "webull_bars", "paper_accounts", "paper_portfolios",
                    "paper_automation_runs", "decisions", "option_iv", "paper_risk",
                } <= tables)
                self.assertEqual(
                    connection.execute("SELECT name FROM workstation_profiles WHERE id=?", (DEFAULT_PROFILE_ID,)).fetchone(),
                    ("Default",),
                )
                self.assertEqual(
                    connection.execute("SELECT profile_id FROM paper_portfolios WHERE id='live'").fetchone(),
                    (DEFAULT_PROFILE_ID,),
                )
                triggers = {row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                )}
                self.assertEqual(triggers, {
                    "save_mark_INSERT", "save_mark_UPDATE", "scanner_stock_fill", "scanner_option_fill",
                    "paper_accounts_not_live_insert", "paper_accounts_not_live_update",
                    "paper_portfolios_not_live_insert", "paper_portfolios_not_live_update",
                    "live_accounts_not_paper_insert", "live_accounts_not_paper_update",
                    "profile_keeps_live_accounts_delete", "profile_keeps_live_accounts_update",
                    "live_intent_starts_prepared", "live_intent_sent_once", "live_intent_final", "live_intent_terms",
                    "live_intent_bound_once", "live_intent_kept", "live_event_kept", "live_event_fixed",
                    "live_activation_needs_taxable_insert", "live_activation_needs_taxable_update",
                    "live_activation_ends_with_execution", "live_activation_keeps_its_account", "live_intent_fills_only_grow",
                    "live_automation_runs_kept", "live_automation_lots_kept", "live_automation_orders_kept",
                    "live_automation_events_kept", "live_automation_events_fixed", "live_automation_ordered_jobs_kept",
                    "news_fts_article_insert", "news_fts_article_update", "news_fts_article_delete",
                    "news_fts_ticker_insert", "news_fts_ticker_update", "news_fts_ticker_delete",
                })
                indexes = {row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )}
                self.assertTrue({
                    "observations_exact_message", "observations_receipt_order",
                    "one_active_paper_run", "chart_chat_assessment_scope",
                    "paper_pnl_account_id",
                } <= indexes)
                plan = "\n".join(str(row[-1]) for row in connection.execute(
                    """EXPLAIN QUERY PLAN SELECT prev.realized FROM paper_pnl prev
                       WHERE prev.account_id='live' AND prev.id<10 ORDER BY prev.id DESC LIMIT 1"""
                ))
                self.assertIn("paper_pnl_account_id", plan)
                self.assertNotIn("TEMP B-TREE", plan)

    def test_v19_preserves_v18_positions_settings_cards_and_scanner_targets(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "v18.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 18):
                migrate_database(path)
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript("""
                    INSERT INTO paper_automation_runs (id, book, symbol, interval, strategy, short_window,
                        long_window, started_at, test_mode) VALUES ('run','live','SPY','1m','sma',2,3,'start',0);
                    INSERT INTO automation_run_settings (run, strategy, horizon) VALUES ('run','sma','scalp');
                    INSERT INTO paper_automation_jobs (id, run_id, book, symbol, interval, strategy, candle, cutoff, status)
                        VALUES ('job','run','live','SPY','1m','sma','start','end','pending');
                    INSERT INTO automation_positions (id, run, book, symbol, code, instrument, venue,
                        quantity, entry_price, exit_plan, created_at, status)
                        VALUES ('lot','run','live','SPY','SPY','stock','local',3,'100','{}','start','open');
                    INSERT INTO scanner_exit_targets (rowid,job,position) VALUES (23,'job','lot');
                    INSERT INTO strategy_sweeps (id, generated_at, finished_at, horizons, symbols, pass_bar, tax_rate)
                        VALUES ('sweep','start','end','["scalp"]','["SPY"]','{}',0.3);
                    INSERT INTO strategy_scorecards (rowid,symbol,horizon,interval,strategy,sweep_id,generated_at,passed,scorecard)
                        VALUES (41,'SPY','scalp','1m','sma','sweep','end',1,'{}');
                """)
                tables = ("automation_run_settings", "automation_positions", "scanner_exit_targets", "strategy_scorecards")
                before = {table: db.execute(f"SELECT rowid, * FROM {table}").fetchall() for table in tables}
            migrate_database(path)
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                self.assertEqual(db.execute("PRAGMA quick_check").fetchall(), [("ok",)])
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                before["automation_run_settings"] = [(*row, "legacy") for row in before["automation_run_settings"]]
                self.assertEqual({table: db.execute(f"SELECT rowid, * FROM {table}").fetchall() for table in tables}, before)
                db.execute("UPDATE automation_positions SET status='unresolved_exit' WHERE id='lot'")
                db.execute("UPDATE automation_run_settings SET horizon='multi_sleeve', mode='active' WHERE run='run'")
                db.execute("UPDATE strategy_scorecards SET horizon='guided' WHERE sweep_id='sweep'")

    def test_v19_news_search_updates_and_joins_to_publication_time(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "primary.sqlite3"
            migrate_database(path)
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("INSERT INTO news_articles (id, provider, article_uid, published_utc, fetched_at, title) "
                           "VALUES (1,'wire','story','2026-01-02','2026-01-03','Markets open')")
                db.execute("INSERT INTO news_article_tickers (article_id,symbol) VALUES (1,'AAPL')")
                query = "SELECT id FROM news_fts JOIN news_articles ON id=news_fts.rowid WHERE news_fts MATCH ? AND published_utc <= ?"
                self.assertEqual(db.execute(query, ("AAPL", "2026-01-01")).fetchall(), [])
                self.assertEqual(db.execute(query, ("AAPL", "2026-01-02")).fetchall(), [(1,)])
                db.execute("UPDATE news_article_tickers SET symbol='MSFT' WHERE article_id=1")
                self.assertEqual(db.execute(query, ("AAPL", "2026-01-02")).fetchall(), [])
                self.assertEqual(db.execute(query, ("MSFT", "2026-01-02")).fetchall(), [(1,)])
                db.execute("DELETE FROM news_articles WHERE id=1")
                self.assertEqual(db.execute("SELECT rowid FROM news_fts").fetchall(), [])
                self.assertEqual(db.execute("SELECT * FROM news_article_tickers").fetchall(), [])

    def test_early_stamped_v13_database_regains_the_pnl_index_idempotently(self):
        """Prompt 87 (R1 G14): a database stamped v13 before the index joined v13 gets it on the next start."""
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "early-v13.sqlite3"
            migrate_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DROP INDEX paper_pnl_account_id")
            rows_before = self._pnl_rows(path)
            migrate_database(path)
            migrate_database(path)   # a second start is a read-only no-op
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertTrue(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='paper_pnl_account_id'").fetchone())
            self.assertEqual(self._pnl_rows(path), rows_before)

    def test_early_v13_database_regains_the_pnl_index_while_upgrading(self):
        """The v14 step must not skip the stamped v13 repair until the following start."""
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "early-v13-upgrade.sqlite3"
            with patch.object(database, "SCHEMA_VERSION", 13):
                migrate_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DROP INDEX paper_pnl_account_id")
            migrate_database(path)
            with closing(sqlite3.connect(path)) as connection:
                self.assertTrue(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='paper_pnl_account_id'").fetchone())

    @staticmethod
    def _pnl_rows(path):
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute("SELECT * FROM paper_pnl ORDER BY id").fetchall()

    def test_bars_database_gets_only_recording_schema(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "paper-bars.sqlite3"
            migrate_database(path, BARS)
            with closing(sqlite3.connect(path)) as connection, connection:
                tables = {row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
                self.assertTrue({"schema_metadata", "observations", "webull_bars"} <= tables)
                self.assertNotIn("paper_accounts", tables)
                self.assertEqual(connection.execute("SELECT kind FROM schema_metadata").fetchone(), (BARS,))
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_legacy_rows_survive_column_and_schema_upgrade(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "legacy.sqlite3"
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("""CREATE TABLE observations (
                    id INTEGER PRIMARY KEY, source TEXT NOT NULL, ticker TEXT NOT NULL,
                    source_time_ms INTEGER NOT NULL CHECK(source_time_ms > 0), received_at_utc TEXT NOT NULL,
                    source_message_json TEXT NOT NULL CHECK(json_valid(source_message_json)),
                    source_event_id TEXT, revision_of_id INTEGER REFERENCES observations(id))""")
                connection.execute("""CREATE TABLE paper_accounts (
                    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, cash TEXT NOT NULL,
                    shares INTEGER NOT NULL DEFAULT 0 CHECK(shares >= 0), cost_basis TEXT NOT NULL DEFAULT '0',
                    realized TEXT NOT NULL DEFAULT '0', cursor_id INTEGER REFERENCES observations(id))""")
                connection.execute("""CREATE TABLE paper_orders (
                    id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES paper_accounts(id),
                    request_id TEXT NOT NULL, symbol TEXT NOT NULL, action TEXT NOT NULL, side TEXT NOT NULL,
                    requested_quantity TEXT, quantity INTEGER, submitted_at TEXT NOT NULL, after_id INTEGER NOT NULL,
                    status TEXT NOT NULL, reason TEXT, UNIQUE(account_id, request_id))""")
                connection.execute("""CREATE TABLE workstation_profiles (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, avatar TEXT NOT NULL, bio TEXT NOT NULL)""")
                connection.execute("""CREATE TABLE paper_portfolios (
                    id TEXT PRIMARY KEY REFERENCES paper_accounts(id),
                    profile_id TEXT NOT NULL REFERENCES workstation_profiles(id),
                    name TEXT NOT NULL, symbol TEXT NOT NULL)""")
                connection.execute("INSERT INTO workstation_profiles VALUES ('owner', 'Legacy', 'L', '')")
                connection.execute("INSERT INTO paper_accounts (id, symbol, cash) VALUES ('book', 'MSFT', '2500')")
                connection.execute("INSERT INTO paper_portfolios VALUES ('book', 'owner', 'Old book', 'O')")
                connection.execute("""INSERT INTO paper_orders
                    (account_id, request_id, symbol, action, side, quantity, submitted_at, after_id, status)
                    VALUES ('book', 'request', 'MSFT', 'buy', 'buy', 2, '2026-01-01T00:00:00+00:00', 0, 'filled')""")
            migrate_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("SELECT cash FROM paper_accounts WHERE id='book'").fetchone(), ("2500",))
                self.assertEqual(connection.execute(
                    "SELECT name, starting_cash FROM paper_portfolios WHERE id='book'"
                ).fetchone(), ("Old book", "1000"))
                columns = {row[1] for row in connection.execute("PRAGMA table_info(paper_orders)")}
                self.assertTrue({"order_type", "trigger_price", "cancelled_at", "checked_id"} <= columns)
                self.assertEqual(connection.execute(
                    "SELECT symbol, quantity, order_type FROM paper_orders WHERE request_id='request'"
                ).fetchone(), ("MSFT", 2, "market"))
                self.assertFalse(connection.execute("PRAGMA foreign_key_check").fetchall())

    @_mark("thread")
    def test_repeated_and_concurrent_startup_is_idempotent(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            for iteration in range(12):
                path = root / f"concurrent-{iteration}.sqlite3"
                barrier = Barrier(4, timeout=5)

                def start(_):
                    barrier.wait()
                    migrate_database(path)

                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(start, range(4)))
            initialize_workspace(path)
            initialize_workspace(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM workstation_profiles").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM paper_portfolios").fetchone()[0], 1)

    def test_current_schema_startup_does_not_rewrite_metadata(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "current.sqlite3"
            migrate_database(path)
            with closing(sqlite3.connect(path)) as observer:
                before = observer.execute("PRAGMA data_version").fetchone()[0]
                migrate_database(path)
                after = observer.execute("PRAGMA data_version").fetchone()[0]
                self.assertEqual(after, before)
                self.assertEqual(
                    observer.execute("SELECT kind, version FROM schema_metadata").fetchone(),
                    (database.PRIMARY, SCHEMA_VERSION),
                )

    def test_unrecognized_nonzero_version_is_rejected_without_claiming_database(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "unknown.sqlite3"
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("PRAGMA user_version = 1")
            with self.assertRaisesRegex(RuntimeError, "unrecognized nonzero schema version"):
                migrate_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertIsNone(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_metadata'"
                ).fetchone())

    def test_failed_migration_rolls_back_schema_and_version(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "rollback.sqlite3"

            def broken(connection):
                connection.execute("CREATE TABLE rollback_probe (id INTEGER)")
                raise RuntimeError("controlled migration failure")

            with patch.dict(database.PRIMARY_MIGRATIONS, {1: broken}):
                with self.assertRaisesRegex(RuntimeError, "controlled migration failure"):
                    migrate_database(path)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
                self.assertIsNone(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rollback_probe'"
                ).fetchone())
                self.assertIsNone(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_metadata'"
                ).fetchone())

    def test_runtime_modules_contain_no_ddl(self):
        ddl = re.compile(r"\b(?:CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|TRIGGER)|ALTER\s+TABLE|DROP\s+(?:TABLE|INDEX|TRIGGER))\b", re.I)
        backend = Path(__file__).resolve().parents[1]
        offenders = []
        for path in backend.glob("*.py"):
            if path.name == "database.py":
                continue
            if ddl.search(path.read_text(encoding="utf-8")):
                offenders.append(path.name)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
