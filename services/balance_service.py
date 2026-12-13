"""Starting balance for Safe-to-Spend (DA v1.2 #3 and #5).

#3 Bank balance is authoritative: per in-scope account, the latest
   account_balance_snapshots.balance (not available_balance) plus the
   account's source='manual' transactions entered after the snapshot was
   captured (transactions.created_at > snapshot.captured_at), so a manual
   entry moves the forecast immediately, even on the snapshot's own day
   (Tier 0). If the account has no snapshot, the ledger
   SUM(amount). The ledger sum is always reported alongside for drift.
#5 Scope is explicit: only active accounts with include_in_safe_to_spend
   = TRUE contribute to the total. Other active accounts are reported in
   other_accounts and never added to the total.

Read-only.
"""
from db import get_db
from repositories.balance_repository import (
    get_active_accounts,
    get_latest_snapshots_with_capture,
    get_ledger_sums_by_account,
    get_manual_sum_entered_after,
)


def _account_line(conn, account, snapshots, ledger_sums):
    ledger_sum = float(ledger_sums.get(account["id"], 0.0) or 0.0)
    snapshot = snapshots.get(account["id"])
    if snapshot is not None:
        bank_balance = float(snapshot["balance"])
        # Manual entries made after the bank balance was fetched.
        manual_since = float(
            get_manual_sum_entered_after(conn, account["id"], snapshot["captured_at"])
        )
        return {
            "account_id": account["id"],
            "account_name": account["account_name"],
            "source": "bank",
            "balance": bank_balance + manual_since,
            "bank_balance": bank_balance,
            "manual_since_snapshot": manual_since,
            "as_of": snapshot["balance_date"],
            "snapshot_captured_at": snapshot["captured_at"],
            "ledger_sum": ledger_sum,
            "drift": bank_balance - ledger_sum,
        }
    return {
        "account_id": account["id"],
        "account_name": account["account_name"],
        "source": "ledger",
        "balance": ledger_sum,
        "bank_balance": None,
        "manual_since_snapshot": None,   # not applicable without a snapshot
        "as_of": None,
        "snapshot_captured_at": None,
        "ledger_sum": ledger_sum,
        "drift": None,                   # no bank balance to compare against
    }


def get_starting_balance() -> dict:
    conn = get_db()
    try:
        accounts = get_active_accounts(conn)
        snapshots = get_latest_snapshots_with_capture(conn)
        ledger_sums = get_ledger_sums_by_account(conn)
        per_account, other_accounts = [], []
        for account in accounts:
            line = _account_line(conn, account, snapshots, ledger_sums)
            (per_account if account["include_in_safe_to_spend"] else other_accounts).append(line)
    finally:
        conn.close()

    return {
        "total": sum(line["balance"] for line in per_account),
        "per_account": per_account,
        "other_accounts": other_accounts,
    }


def get_in_scope_account_ids(starting_balance: dict | None = None) -> set:
    """Account ids that contribute to Safe-to-Spend (active and flagged).

    Pass an existing get_starting_balance() result to reuse it; otherwise
    it is computed.
    """
    if starting_balance is None:
        starting_balance = get_starting_balance()
    return {line["account_id"] for line in starting_balance["per_account"]}


def filter_in_scope_events(events, in_scope_ids=None):
    """Recurring events whose account contributes to Safe-to-Spend."""
    if in_scope_ids is None:
        in_scope_ids = get_in_scope_account_ids()
    return [e for e in events if e["account_id"] in in_scope_ids]
