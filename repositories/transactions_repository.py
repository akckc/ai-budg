from db import get_db

# -----------------------------
# Transactions Repository
# -----------------------------

def insert_transaction(conn, date, description, amount,
                       balance=None, category=None, source='unknown',
                       user_id=None, merchant_id=None, merchant_normalized=None,
                       account_id=None, account_name=None, source_id=None):
    """
    Inserts a transaction into the DB.

    * If ``account_id`` is provided it will be used directly.  Otherwise the
      account named by ``account_name`` (defaulting to "Primary Account") is
      looked up/created and its id used.  The previous signature accepted an
      explicit ``account_name`` positional argument; the new form is
      backwards-compatible for callers that continue to pass ``conn`` as the
      first argument and ``account_name`` as a keyword.

    Raises ``ValueError`` on unique‑constraint violations.
    """
    # resolve account identifier
    if account_id is None:
        if not account_name:
            account_name = "Primary Account"
        # ensure account exists
        account_row = conn.execute(
            "SELECT id FROM accounts WHERE account_name = ?", (account_name,)
        ).fetchone()
        if account_row:
            account_id = account_row[0]
        else:
            conn.execute(
                "INSERT INTO accounts (id, account_name) VALUES (nextval('accounts_id_seq'), ?)", (account_name,)
            )
            account_id = conn.execute(
                "SELECT id FROM accounts WHERE account_name = ?", (account_name,)
            ).fetchone()[0]

    try:
        conn.execute(
            """
            INSERT INTO transactions
            (account_id, date, description, amount, balance, category, source, user_id, merchant_id, merchant_normalized, source_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (account_id, date, description, amount, balance, category, source, user_id, merchant_id, merchant_normalized, source_id)
        )
    except Exception as e:
        msg = str(e).lower()
        if "unique" in msg:
            raise ValueError("Duplicate transaction (unique constraint)")
        else:
            raise

def transaction_exists(conn, account_name, date, description, amount):
    """
    Checks if a transaction already exists.
    """
    if not account_name:
        account_name = "Primary Account"

    row = conn.execute(
        """
        SELECT 1
        FROM transactions t
        JOIN accounts a ON t.account_id = a.id
        WHERE a.account_name = ? AND t.date = ? AND t.description = ? AND t.amount = ?
        """,
        (account_name, date, description, amount)
    ).fetchone()

    return bool(row)

def get_all_transactions(conn, account_name=None, limit=None):
    """
    Returns all transactions, optionally filtered by account_name and limited.
    """
    query = """
    SELECT t.id, a.account_name, t.date, t.description, t.amount,
           t.balance, t.category, t.source, t.user_id, t.merchant_id, t.merchant_normalized, t.created_at
    FROM transactions t
    JOIN accounts a ON t.account_id = a.id
    """
    params = []
    if account_name:
        query += " WHERE a.account_name = ?"
        params.append(account_name)

    query += " ORDER BY t.date DESC"
    if limit:
        query += " LIMIT ?"
        params.append(limit)

    rows = conn.execute(query, params).fetchall()
    return rows


def get_transactions_filtered(conn, start_date=None, end_date=None, category=None, account_id=None,
                              uncategorized=False):
    """
    Returns transactions filtered by optional date range, category, and account_id.
    ``uncategorized=True`` keeps only rows whose category is NULL or blank.
    """
    query = """
    SELECT t.id, t.account_id, a.account_name, t.date, t.description, t.amount,
           t.balance, t.category, t.source, t.user_id, t.merchant_id, t.merchant_normalized, t.created_at
    FROM transactions t
    JOIN accounts a ON t.account_id = a.id
    WHERE 1=1
    """
    params = []

    if start_date:
        query += " AND t.date >= ?"
        params.append(start_date)

    if end_date:
        query += " AND t.date <= ?"
        params.append(end_date)

    if category:
        query += " AND t.category = ?"
        params.append(category)

    if account_id is not None:
        query += " AND t.account_id = ?"
        params.append(account_id)

    if uncategorized:
        query += " AND (t.category IS NULL OR TRIM(t.category) = '')"

    query += " ORDER BY t.date DESC, t.id DESC"

    rows = conn.execute(query, params).fetchall()
    return [
        {
            "id": r[0],
            "account_id": r[1],
            "account_name": r[2],
            "date": r[3],
            "description": r[4],
            "amount": r[5],
            "balance": r[6],
            "category": r[7],
            "source": r[8],
            "user_id": r[9],
            "merchant_id": r[10],
            "merchant_normalized": r[11],
            "created_at": r[12],
        }
        for r in rows
    ]

def get_transaction_by_id(conn, transaction_id):
    """
    Returns a single transaction by its ID.
    """
    row = conn.execute(
        """
        SELECT t.id, a.account_name, t.date, t.description, t.amount,
               t.balance, t.category, t.source, t.user_id, t.merchant_id, t.merchant_normalized, t.created_at
        FROM transactions t
        JOIN accounts a ON t.account_id = a.id
        WHERE t.id = ?
        """,
        (transaction_id,)
    ).fetchone()
    return row

def update_category(conn, transaction_id, new_category):
    """
    Updates the category of a transaction.
    """
    conn.execute(
        "UPDATE transactions SET category = ? WHERE id = ?",
        (new_category, transaction_id)
    )

def delete_transaction(conn, transaction_id):
    """
    Deletes a transaction by ID.
    """
    conn.execute(
        "DELETE FROM transactions WHERE id = ?",
        (transaction_id,)
    )

def delete_transactions(conn, transaction_ids: list[int]) -> int:
    """
    Deletes multiple transactions by their IDs.

    Returns the number of rows actually deleted.
    """
    if not transaction_ids:
        return 0
    placeholders = ", ".join("?" for _ in transaction_ids)
    # Count rows that actually exist before deleting
    existing = conn.execute(
        f"SELECT COUNT(*) FROM transactions WHERE id IN ({placeholders})",
        transaction_ids,
    ).fetchone()
    actual_count = existing[0] if existing else 0
    conn.execute(
        f"DELETE FROM transactions WHERE id IN ({placeholders})",
        transaction_ids,
    )
    return actual_count