# -----------------------------
# Balance Repository
# DB access only (caller passes conn).
# -----------------------------


def get_active_accounts(conn):
    """Active accounts with their Safe-to-Spend scope flag, ordered by id."""
    rows = conn.execute(
        """
        SELECT id, account_name, COALESCE(include_in_safe_to_spend, FALSE)
        FROM accounts
        WHERE COALESCE(active, TRUE)
        ORDER BY id
        """
    ).fetchall()
    return [
        {"id": r[0], "account_name": r[1], "include_in_safe_to_spend": bool(r[2])}
        for r in rows
    ]


def get_ledger_sums_by_account(conn):
    """Return {account_id: SUM(amount)} over all ledger transactions."""
    rows = conn.execute(
        "SELECT account_id, SUM(amount) FROM transactions GROUP BY account_id"
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def get_latest_snapshots_with_capture(conn):
    """Return {account_id: {"balance", "balance_date", "captured_at"}} for each
    account's newest snapshot (same ordering as get_latest_balance_snapshots)."""
    rows = conn.execute(
        """
        SELECT account_id, balance, balance_date, captured_at
        FROM account_balance_snapshots
        QUALIFY row_number() OVER (
            PARTITION BY account_id ORDER BY balance_date DESC, id DESC
        ) = 1
        """
    ).fetchall()
    return {r[0]: {"balance": r[1], "balance_date": r[2], "captured_at": r[3]} for r in rows}


def get_manual_sum_entered_after(conn, account_id, after_ts):
    """SUM(amount) of the account's source='manual' transactions whose
    created_at is strictly after after_ts."""
    return conn.execute(
        """
        SELECT COALESCE(SUM(amount), 0)
        FROM transactions
        WHERE account_id = ? AND source = 'manual' AND created_at > ?
        """,
        (account_id, after_ts),
    ).fetchone()[0]
