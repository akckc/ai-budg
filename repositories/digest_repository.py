# -----------------------------
# Digest Repository
# DB access only. Callers pass an open connection and own close.
# -----------------------------


def record_digest_run(conn, sent_at, digest_date, recipients, status, error=None):
    """Insert a digest_runs row and return its id."""
    return conn.execute(
        """
        INSERT INTO digest_runs (sent_at, digest_date, recipients, status, error)
        VALUES (?, ?, ?, ?, ?)
        RETURNING id
        """,
        (sent_at, digest_date, recipients, status, error),
    ).fetchone()[0]


def has_successful_digest_for_date(conn, digest_date):
    row = conn.execute(
        "SELECT 1 FROM digest_runs WHERE digest_date = ? AND status = 'success' LIMIT 1",
        (digest_date,),
    ).fetchone()
    return row is not None


def get_last_successful_digest_sent_at(conn, before=None):
    """sent_at of the most recent successful digest (strictly before ``before`` if given)."""
    sql = "SELECT MAX(sent_at) FROM digest_runs WHERE status = 'success'"
    params = ()
    if before is not None:
        sql += " AND sent_at < ?"
        params = (before,)
    return conn.execute(sql, params).fetchone()[0]


def get_transactions_created_between(conn, since, until):
    """(date, description, amount) for transactions with since < created_at <= until."""
    return conn.execute(
        """
        SELECT date, description, amount
        FROM transactions
        WHERE created_at > ? AND created_at <= ?
        ORDER BY created_at, id
        """,
        (since, until),
    ).fetchall()


def count_uncategorized_transactions(conn):
    row = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE category IS NULL OR TRIM(category) = ''"
    ).fetchone()
    return int(row[0])
