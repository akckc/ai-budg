import duckdb
import logging

DB_FILE = "data/budget.duckdb"

# -----------------------------
# Logging
# -----------------------------
logging.basicConfig(
    filename="db_setup.log",
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

def log_info(msg):
    logging.info(msg)
    print(msg)

def log_error(msg):
    logging.error(msg)
    print(msg)

# -----------------------------
# Get a DB connection
# -----------------------------
def get_db():
    """
    Returns a new DuckDB connection.
    """
    return duckdb.connect(DB_FILE)

# -----------------------------
# Initialize database schema
# -----------------------------
def _run_step(conn, label, fn):
    """Run one init/migration step; log and continue on failure.

    DuckDB connections are in autocommit mode, so a failed statement does not
    leave an open transaction behind; there is nothing to roll back.
    """
    try:
        fn(conn)
        log_info(f"{label} ensured.")
        return True
    except Exception as e:
        log_error(f"init_db step failed [{label}]: {e}")
        return False


def _ensure_accounts(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY,
            account_name VARCHAR NOT NULL UNIQUE,
            institution VARCHAR,
            account_type VARCHAR CHECK(account_type IN ('checking','savings','credit')),
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)


def _ensure_transactions(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS transactions_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id BIGINT PRIMARY KEY DEFAULT nextval('transactions_id_seq'),
            account_id BIGINT NOT NULL,
            date DATE NOT NULL,
            description TEXT NOT NULL,
            amount DOUBLE NOT NULL,
            balance DOUBLE,
            category TEXT,
            source TEXT DEFAULT 'manual',
            source_id TEXT,
            reconciliation_status TEXT DEFAULT 'pending',
            user_id BIGINT,
            merchant_id BIGINT,
            merchant_normalized TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(account_id, date, description, amount)
        );
        """)


def _backfill_reconciliation_defaults(conn):
    conn.execute("""
        UPDATE transactions 
        SET source = 'manual', reconciliation_status = 'matched' 
        WHERE source IS NULL OR reconciliation_status IS NULL;
        """)


def _ensure_category_rules(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS category_rules_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS category_rules (
            id INTEGER PRIMARY KEY DEFAULT nextval('category_rules_id_seq'),
            pattern VARCHAR NOT NULL,
            category VARCHAR NOT NULL,
            min_amount DOUBLE,
            max_amount DOUBLE
        );
        """)


def _ensure_category_budgets(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS category_budgets (
            category_name TEXT PRIMARY KEY,
            monthly_budget REAL,
            active BOOLEAN NOT NULL DEFAULT TRUE
        );
        """)


def _ensure_ingestion_runs(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS ingestion_runs_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ingestion_runs (
            id BIGINT PRIMARY KEY DEFAULT nextval('ingestion_runs_id_seq'),
            filename VARCHAR NOT NULL,
            inserted_count INTEGER NOT NULL,
            skipped_count INTEGER NOT NULL,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)


def _ensure_indexes(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_account_date ON transactions(account_id, date);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category);")


def _ensure_primary_account(conn):
    conn.execute("""
        INSERT INTO accounts (id, account_name, institution, account_type)
        SELECT 1, 'Primary Account', 'Unknown', 'checking'
        WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE id = 1);
        """)


def _ensure_accounts_id_seq(conn):
    # accounts.id has no default. Must run after _ensure_primary_account so a
    # fresh DB starts at 2; existing DBs start past MAX(id).
    # CREATE SEQUENCE needs a literal START, so compute it in Python.
    seq_exists = conn.execute(
        "SELECT COUNT(*) FROM duckdb_sequences() WHERE sequence_name = 'accounts_id_seq'"
    ).fetchone()[0]
    if not seq_exists:
        start = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM accounts").fetchone()[0]
        conn.execute(f"CREATE SEQUENCE accounts_id_seq START {int(start)}")
        log_info(f"Created accounts_id_seq starting at {int(start)}.")


def _ensure_recurring_events(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS recurring_events_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recurring_events (
        id BIGINT PRIMARY KEY,
        account_id BIGINT NOT NULL,

        name VARCHAR NOT NULL,
        amount DOUBLE NOT NULL,
        category VARCHAR,

        frequency VARCHAR NOT NULL,  -- 'monthly' | 'biweekly'

        day_of_month INTEGER,        -- monthly
        anchor_date DATE NOT NULL,   -- biweekly reference

        active BOOLEAN DEFAULT TRUE
        );
        """)


def _migrate_recurring_allow_consume(conn):
    conn.execute("ALTER TABLE recurring_events ADD COLUMN IF NOT EXISTS allow_consume BOOLEAN DEFAULT TRUE")


def _migrate_recurring_amount_tolerance_pct(conn):
    # Per-event amount tolerance for linking transactions to recurring events
    # (replaces the hard-coded 2%). One-time: 'KC BPU' (variable utility bill)
    # gets 30 only in the run that adds the column, so a later edit sticks.
    exists = conn.execute(
        """
        SELECT COUNT(*) FROM duckdb_columns()
        WHERE table_name = 'recurring_events' AND column_name = 'amount_tolerance_pct'
        """
    ).fetchone()[0]
    if exists:
        return
    conn.execute("BEGIN TRANSACTION")
    try:
        conn.execute(
            "ALTER TABLE recurring_events ADD COLUMN amount_tolerance_pct DOUBLE DEFAULT 2.0"
        )
        updated = conn.execute(
            "UPDATE recurring_events SET amount_tolerance_pct = 30.0 "
            "WHERE name = 'KC BPU' AND active = TRUE RETURNING id"
        ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")  # explicit BEGIN above, so a transaction is active
        raise
    log_info("Added recurring_events.amount_tolerance_pct column.")
    log_info(f"Set amount_tolerance_pct = 30 on {len(updated)} active 'KC BPU' event(s).")


def _migrate_transactions_recurring_event_id(conn):
    conn.execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS recurring_event_id BIGINT")


def _ensure_ai_category_suggestions(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ai_category_suggestions (
            merchant_normalized TEXT PRIMARY KEY,
            suggested_category TEXT NOT NULL,
            model TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)


# --- SimpleFIN (DA v1.2 amendments #1, #3, #5) ---

def _migrate_accounts_simplefin_account_id(conn):
    conn.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS simplefin_account_id VARCHAR")


def _migrate_accounts_sync_start_date(conn):
    conn.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS sync_start_date DATE")


def _migrate_accounts_include_in_safe_to_spend(conn):
    # True one-time migration: account id 1 (Primary Account, CapFed) is flagged
    # only in the run that adds the column. If the column already exists, do
    # nothing, so unflagging every account later is never undone by init_db().
    # Column add + flag run in one explicit transaction so a failed UPDATE
    # can't leave the column added but the flag never set.
    exists = conn.execute(
        """
        SELECT COUNT(*) FROM duckdb_columns()
        WHERE table_name = 'accounts' AND column_name = 'include_in_safe_to_spend'
        """
    ).fetchone()[0]
    if exists:
        return
    conn.execute("BEGIN TRANSACTION")
    try:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN include_in_safe_to_spend BOOLEAN DEFAULT FALSE"
        )
        updated = conn.execute(
            "UPDATE accounts SET include_in_safe_to_spend = TRUE WHERE id = 1 RETURNING id"
        ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")  # explicit BEGIN above, so a transaction is active
        raise
    log_info("Added accounts.include_in_safe_to_spend column.")
    if updated:
        log_info("Flagged account id 1 (Primary Account) as include_in_safe_to_spend.")
    else:
        log_info("No account flagged include_in_safe_to_spend: account id 1 not found.")


def _ensure_account_balance_snapshots(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS account_balance_snapshots_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_balance_snapshots (
            id BIGINT PRIMARY KEY DEFAULT nextval('account_balance_snapshots_id_seq'),
            account_id BIGINT NOT NULL,
            balance DOUBLE NOT NULL,
            available_balance DOUBLE,
            balance_date TIMESTAMP NOT NULL,
            captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(account_id, balance_date)
        );
        """)


def _ensure_sync_runs(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS sync_runs_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_runs (
            id BIGINT PRIMARY KEY DEFAULT nextval('sync_runs_id_seq'),
            source VARCHAR,
            started_at TIMESTAMP,
            finished_at TIMESTAMP,
            status VARCHAR CHECK(status IN ('success','partial','error')),
            inserted_count INTEGER,
            skipped_count INTEGER,
            collision_count INTEGER,
            error_messages TEXT
        );
        """)


def _ensure_digest_runs(conn):
    conn.execute("CREATE SEQUENCE IF NOT EXISTS digest_runs_id_seq;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS digest_runs (
            id BIGINT PRIMARY KEY DEFAULT nextval('digest_runs_id_seq'),
            sent_at TIMESTAMP,
            digest_date DATE,
            recipients INTEGER,
            status VARCHAR,
            error TEXT
        );
        """)


# Order matters where noted (e.g. primary account before accounts_id_seq).
_INIT_STEPS = [
    ("Accounts table", _ensure_accounts),
    ("Transactions table", _ensure_transactions),
    ("Reconciliation defaults backfill", _backfill_reconciliation_defaults),
    ("Category rules table", _ensure_category_rules),
    ("Category budgets table", _ensure_category_budgets),
    ("Ingestion runs table", _ensure_ingestion_runs),
    ("Indexes", _ensure_indexes),
    ("Default primary account", _ensure_primary_account),
    ("accounts_id_seq", _ensure_accounts_id_seq),
    ("Recurring events table", _ensure_recurring_events),
    ("recurring_events.allow_consume column", _migrate_recurring_allow_consume),
    ("recurring_events.amount_tolerance_pct column + one-time KC BPU 30%",
     _migrate_recurring_amount_tolerance_pct),
    ("transactions.recurring_event_id column", _migrate_transactions_recurring_event_id),
    ("AI category suggestions table", _ensure_ai_category_suggestions),
    ("accounts.simplefin_account_id column", _migrate_accounts_simplefin_account_id),
    ("accounts.sync_start_date column", _migrate_accounts_sync_start_date),
    ("accounts.include_in_safe_to_spend column + one-time account 1 flag", _migrate_accounts_include_in_safe_to_spend),
    ("Account balance snapshots table", _ensure_account_balance_snapshots),
    ("Sync runs table", _ensure_sync_runs),
    ("Digest runs table", _ensure_digest_runs),
]


def init_db():
    """Ensure schema. Every step is idempotent and independent: a failing
    step is logged and the remaining steps still run."""
    conn = get_db()
    try:
        failed = [label for label, fn in _INIT_STEPS if not _run_step(conn, label, fn)]
        if failed:
            log_error(f"init_db completed with {len(failed)} failed step(s): {', '.join(failed)}")
    finally:
        conn.close()
        log_info("Database setup complete and connection closed.")
