# -----------------------------
# SimpleFIN Repository
# DB access only. Callers pass an open connection (same pattern as
# transactions_repository.py) and own commit/close.
# -----------------------------

_ACCOUNT_COLUMNS = (
    "id, account_name, institution, account_type, active, "
    "simplefin_account_id, sync_start_date, include_in_safe_to_spend"
)
_ACCOUNT_KEYS = (
    "id", "account_name", "institution", "account_type", "active",
    "simplefin_account_id", "sync_start_date", "include_in_safe_to_spend",
)
_SYNC_RUN_KEYS = (
    "id", "source", "started_at", "finished_at", "status",
    "inserted_count", "skipped_count", "collision_count", "error_messages",
)


def _row_to_dict(keys, row):
    return dict(zip(keys, row)) if row else None


def get_account_by_simplefin_id(conn, sf_id):
    row = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts WHERE simplefin_account_id = ?",
        (sf_id,),
    ).fetchone()
    return _row_to_dict(_ACCOUNT_KEYS, row)


def list_accounts_with_mapping(conn):
    """All accounts with their SimpleFIN mapping columns (mapped or not)."""
    rows = conn.execute(
        f"SELECT {_ACCOUNT_COLUMNS} FROM accounts ORDER BY id"
    ).fetchall()
    return [_row_to_dict(_ACCOUNT_KEYS, r) for r in rows]


def set_account_mapping(conn, account_id, sf_id, sync_start_date, include_in_safe_to_spend):
    conn.execute(
        """
        UPDATE accounts
        SET simplefin_account_id = ?, sync_start_date = ?, include_in_safe_to_spend = ?
        WHERE id = ?
        """,
        (sf_id, sync_start_date, include_in_safe_to_spend, account_id),
    )


def transaction_exists_by_source_id(conn, account_id, source, source_id):
    row = conn.execute(
        """
        SELECT 1 FROM transactions
        WHERE account_id = ? AND source = ? AND source_id = ?
        LIMIT 1
        """,
        (account_id, source, source_id),
    ).fetchone()
    return row is not None


def get_unlinked_transaction_by_source_id(conn, account_id, source, source_id):
    """(id, amount, date) of the stored transaction if it has no recurring_event_id, else None."""
    return conn.execute(
        """
        SELECT id, amount, date FROM transactions
        WHERE account_id = ? AND source = ? AND source_id = ?
          AND recurring_event_id IS NULL
        LIMIT 1
        """,
        (account_id, source, source_id),
    ).fetchone()


def insert_balance_snapshot(conn, account_id, balance, balance_date, available_balance=None):
    """Insert a snapshot; a duplicate (account_id, balance_date) is ignored.

    Returns True if a row was inserted, False if it already existed.
    """
    rows = conn.execute(
        """
        INSERT INTO account_balance_snapshots (account_id, balance, available_balance, balance_date)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (account_id, balance_date) DO NOTHING
        RETURNING id
        """,
        (account_id, balance, available_balance, balance_date),
    ).fetchall()
    return bool(rows)


def get_latest_balance_snapshots(conn):
    """Return {account_id: (balance, balance_date)} for each account's newest snapshot."""
    rows = conn.execute(
        """
        SELECT account_id, balance, balance_date
        FROM account_balance_snapshots
        QUALIFY row_number() OVER (
            PARTITION BY account_id ORDER BY balance_date DESC, id DESC
        ) = 1
        """
    ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def record_sync_run(conn, source, started_at, finished_at, status,
                    inserted_count=0, skipped_count=0, collision_count=0,
                    error_messages=None):
    """Insert a sync_runs row and return its id."""
    return conn.execute(
        """
        INSERT INTO sync_runs
        (source, started_at, finished_at, status, inserted_count,
         skipped_count, collision_count, error_messages)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (source, started_at, finished_at, status, inserted_count,
         skipped_count, collision_count, error_messages),
    ).fetchone()[0]


def get_last_successful_sync(conn, source=None):
    """Most recent sync_runs row with status 'success' (optionally for one source)."""
    sql = f"SELECT {', '.join(_SYNC_RUN_KEYS)} FROM sync_runs WHERE status = 'success'"
    params = ()
    if source is not None:
        sql += " AND source = ?"
        params = (source,)
    sql += " ORDER BY finished_at DESC NULLS LAST, id DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return _row_to_dict(_SYNC_RUN_KEYS, row)


def get_latest_sync_run(conn, source=None):
    """Most recent sync_runs row of any status (optionally for one source)."""
    sql = f"SELECT {', '.join(_SYNC_RUN_KEYS)} FROM sync_runs"
    params = ()
    if source is not None:
        sql += " WHERE source = ?"
        params = (source,)
    sql += " ORDER BY finished_at DESC NULLS LAST, id DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return _row_to_dict(_SYNC_RUN_KEYS, row)


def get_max_transaction_date_by_account(conn):
    """Return {account_id: max(date)} over the ledger."""
    rows = conn.execute(
        "SELECT account_id, MAX(date) FROM transactions GROUP BY account_id"
    ).fetchall()
    return {r[0]: r[1] for r in rows}
