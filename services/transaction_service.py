from db import get_db
from repositories.transactions_repository import (
    get_all_transactions as repo_get_all_transactions,
    update_category as repo_update_category,
    insert_transaction as repo_insert_transaction,
    get_transaction_by_id as repo_get_transaction_by_id,
    get_transactions_filtered as repo_get_transactions_filtered,
    delete_transactions as repo_delete_transactions,
)
from repositories.transaction_reconciliation_repository import (
    set_transaction_recurring_link as repo_set_recurring_link,
)
from repositories.category_rules_repository import get_all_category_rules
from services.category_rule_engine import evaluate_category
from services.merchant_normalization import normalize_merchant


def get_all_transactions(account_name=None, limit=None):
    """Return transactions, optionally filtering by account.

    Opens and closes a database connection on the caller’s behalf.
    """
    conn = get_db()
    try:
        return repo_get_all_transactions(conn, account_name=account_name, limit=limit)
    finally:
        conn.close()


def update_transaction_category(transaction_id, category):
    conn = get_db()
    try:
        repo_update_category(conn, transaction_id, category)
    finally:
        conn.close()


def add_transaction(*, date, description, amount,
                    balance=None, category=None, source='manual',
                    user_id=None, merchant_id=None,
                    account_id=None, account_name=None, source_id=None):
    """Service wrapper around repository insert.

    Accepts either ``account_id`` or ``account_name``; one of them must
    be set (``account_name`` defaults to ``"Primary Account"``).

    If no category is provided, deterministically evaluates rules.
    
    Normalizes merchant name from description (deterministic transformation).
    """
    conn = get_db()
    try:
        # Normalize merchant name from description
        merchant_normalized = normalize_merchant(description)
        
        # If no category provided, try to apply rules
        if category is None:
            rules = get_all_category_rules(conn)
            category = evaluate_category(description, rules, amount)

        return repo_insert_transaction(
            conn,
            date=date,
            description=description,
            amount=amount,
            balance=balance,
            category=category,
            source=source,
            user_id=user_id,
            merchant_id=merchant_id,
            merchant_normalized=merchant_normalized,
            account_id=account_id,
            account_name=account_name,
            source_id=source_id,
        )
    finally:
        conn.close()


def apply_category_rules_to_transaction(transaction_id):
    """Fetch a transaction, evaluate rules against description, update category.

    Pure function of transaction description and amount + sorted rules.
    Applies deterministically; no impact to balance, amount, or date.
    """
    conn = get_db()
    try:
        # Fetch transaction
        tx = repo_get_transaction_by_id(conn, transaction_id)
        if not tx:
            return

        # Extract description
        description = tx[3]  # description is at index 3 in the SELECT result
        amount = tx[4]

        # Fetch rules and evaluate
        rules = get_all_category_rules(conn)
        matched_category = evaluate_category(description, rules, amount)

        # Update if match found
        if matched_category:
            repo_update_category(conn, transaction_id, matched_category)
    finally:
        conn.close()


def reclassify_all_transactions():
    """Re-apply category rules to all transactions deterministically.

    Fetches all transactions, evaluates each against rules in priority order,
    and updates category if a rule matches.

    Returns count of transactions updated.
    """
    conn = get_db()
    try:
        # Fetch all transactions
        transactions = repo_get_all_transactions(conn)

        # Fetch rules once (sorted by priority)
        rules = get_all_category_rules(conn)

        updated_count = 0
        for tx in transactions:
            transaction_id = tx[0]
            description = tx[3]
            amount = tx[4]

            # Deterministically evaluate
            matched_category = evaluate_category(description, rules, amount)

            # Update if match found
            if matched_category:
                repo_update_category(conn, transaction_id, matched_category)
                updated_count += 1

        return updated_count
    finally:
        conn.close()


def get_filtered_transactions(start_date=None, end_date=None, category=None, account_id=None,
                              uncategorized=False) -> list[dict]:
    conn = get_db()
    try:
        return repo_get_transactions_filtered(
            conn,
            start_date=start_date,
            end_date=end_date,
            category=category,
            account_id=account_id,
            uncategorized=uncategorized,
        )
    finally:
        conn.close()


def get_transactions_for_export(start_date=None, end_date=None, category=None, account_id=None,
                                uncategorized=False) -> list[dict]:
    """Return filtered transactions for CSV export.

    Reuses the same filtering logic as :func:`get_filtered_transactions`.
    When no filters are supplied, all transactions are returned.
    """
    conn = get_db()
    try:
        return repo_get_transactions_filtered(
            conn,
            start_date=start_date,
            end_date=end_date,
            category=category,
            account_id=account_id,
            uncategorized=uncategorized,
        )
    finally:
        conn.close()


def delete_transactions(transaction_ids: list[int]) -> int:
    """Delete transactions by their IDs. Returns number deleted."""
    conn = get_db()
    try:
        return repo_delete_transactions(conn, transaction_ids)
    finally:
        conn.close()


def link_transaction_to_recurring(*, transaction_id: int, recurring_event_id: int | None) -> None:
    """Set or clear the recurring_event_id link on a transaction."""
    repo_set_recurring_link(transaction_id=transaction_id, recurring_event_id=recurring_event_id)
