"""SimpleFIN sync: pull posted transactions + balances into the ledger.

DA v1.2 #1: SimpleFIN is a second ingestion source (source='simplefin').
Idempotent: a transaction already stored with the same (account_id, source,
source_id) is skipped. All transaction writes go through
transaction_service.add_transaction so category rules and merchant
normalization apply exactly as for manual/CSV entries.

run_sync() never raises; it always returns a JSON-serializable dict.
"""
import logging
from datetime import date, datetime, timedelta

from db import get_db
from repositories import simplefin_repository as sf_repo
from repositories.ingestion_repository import record_ingestion_run
from repositories.transaction_reconciliation_repository import _find_matching_recurring_event
from services import simplefin_client
from services import transaction_service

logger = logging.getLogger(__name__)

SOURCE = "simplefin"
LOOKBACK_DAYS = 30


def build_description(description, payee):
    """SimpleFIN description, prefixed with "payee - " when the payee adds
    information (present and not already contained, case-insensitive)."""
    description = (description or "").strip()
    payee = (payee or "").strip()
    if payee and payee.lower() not in description.lower():
        return f"{payee} - {description}" if description else payee
    return description


def _sync_window(mapped_accounts, today):
    starts = [a["sync_start_date"] for a in mapped_accounts if a["sync_start_date"]]
    start = min(starts + [today - timedelta(days=LOOKBACK_DAYS)])
    return start, today


def _sync_account(conn, sf_account, account, result):
    """Snapshot + transactions for one mapped account. Mutates result."""
    acct_result = {
        "account_id": account["id"],
        "account_name": account["account_name"],
        "simplefin_account_id": sf_account.id,
        "snapshot_recorded": False,
        "inserted": 0,
        "skipped": 0,
        "collisions": [],
        "before_sync_start": 0,
        "linked_recurring": 0,
    }
    result["accounts"].append(acct_result)

    try:
        acct_result["snapshot_recorded"] = sf_repo.insert_balance_snapshot(
            conn, account["id"], sf_account.balance, sf_account.balance_date,
            sf_account.available_balance,
        )
    except Exception as e:
        result["errors"].append(
            f"Balance snapshot failed for {account['account_name']}: {type(e).__name__}: {e}"
        )

    sync_start = account["sync_start_date"]
    for txn in sf_account.transactions:
        if txn.posted is None:          # pending; fetch is posted-only, belt and braces
            continue
        if sync_start and txn.posted < sync_start:
            acct_result["before_sync_start"] += 1
            continue
        try:
            if sf_repo.transaction_exists_by_source_id(conn, account["id"], SOURCE, txn.id):
                acct_result["skipped"] += 1
                _link_recurring(conn, account, txn, acct_result)   # backfill older rows
                continue
            description = build_description(txn.description, txn.payee)
            try:
                transaction_service.add_transaction(
                    date=txn.posted,
                    description=description,
                    amount=txn.amount,
                    source=SOURCE,
                    source_id=txn.id,
                    account_id=account["id"],
                )
                acct_result["inserted"] += 1
                _link_recurring(conn, account, txn, acct_result)
            except ValueError:
                # UNIQUE(account_id, date, description, amount): already in the
                # ledger from another source (CSV/manual) or a same-day twin.
                collision = {
                    "date": txn.posted.isoformat(),
                    "description": description,
                    "amount": txn.amount,
                }
                acct_result["collisions"].append(collision)
                logger.warning(
                    "SimpleFIN collision on %s: date=%s description=%r amount=%s",
                    account["account_name"], collision["date"], description, txn.amount,
                )
        except Exception as e:
            result["errors"].append(
                f"Transaction failed for {account['account_name']} on {txn.posted}: "
                f"{type(e).__name__}: {e}"
            )


def _link_recurring(conn, account, txn, acct_result):
    """Tag a stored, unlinked SimpleFIN transaction with its recurring event.

    Same matcher CSV import uses (amount within the event's
    amount_tolerance_pct, date within ±5 days of an
    occurrence). Without this link the projection can't see a bill as paid,
    and A4's overdue carry-forward would double-count it against the bank
    balance.
    """
    row = sf_repo.get_unlinked_transaction_by_source_id(conn, account["id"], SOURCE, txn.id)
    if row is None:
        return
    txn_id, amount, txn_date = row
    event_id = _find_matching_recurring_event(conn, amount, txn_date)
    if event_id is not None:
        transaction_service.link_transaction_to_recurring(
            transaction_id=txn_id, recurring_event_id=event_id,
        )
        acct_result["linked_recurring"] += 1


def _status(result):
    if result["fatal"]:
        return "error"
    if result["errors"]:
        return "partial"
    return "success"


def run_sync(today=None):
    """Run one SimpleFIN sync. Returns a JSON-serializable result dict."""
    today = today or date.today()
    started_at = datetime.now()
    result = {
        "status": None,
        "started_at": started_at,
        "finished_at": None,
        "start_date": None,
        "end_date": None,
        "inserted_count": 0,
        "skipped_count": 0,
        "collision_count": 0,
        "accounts": [],
        "unmapped": [],
        "errors": [],
        "fatal": False,
        "sync_run_id": None,
        "ingestion_run_id": None,
    }

    conn = None
    try:
        conn = get_db()
        mapped = [a for a in sf_repo.list_accounts_with_mapping(conn) if a["simplefin_account_id"]]
        start, end = _sync_window(mapped, today)
        result["start_date"], result["end_date"] = start, end

        # Posted only (include_pending=False). One request per sync.
        response = simplefin_client.fetch_accounts(start, end, include_pending=False)
        result["errors"].extend(response.errors)   # verbatim from SimpleFIN

        by_sf_id = {a["simplefin_account_id"]: a for a in mapped}
        for sf_account in response.accounts:
            account = by_sf_id.get(sf_account.id)
            if account is None:
                result["unmapped"].append({
                    "simplefin_account_id": sf_account.id,
                    "name": sf_account.name,
                    "org_name": sf_account.org_name,
                })
                continue
            _sync_account(conn, sf_account, account, result)
    except simplefin_client.SimpleFINError as e:
        result["fatal"] = True
        result["errors"].append(str(e))            # already free of URL/credentials
    except Exception as e:
        result["fatal"] = True
        result["errors"].append(f"Sync failed: {type(e).__name__}: {e}")
        logger.exception("SimpleFIN sync failed")
    finally:
        if conn is not None:
            conn.close()

    for a in result["accounts"]:
        result["inserted_count"] += a["inserted"]
        result["skipped_count"] += a["skipped"]
        result["collision_count"] += len(a["collisions"])
    result["status"] = _status(result)
    result["finished_at"] = datetime.now()

    _record_runs(result)
    return _serializable(result)


def _record_runs(result):
    conn = None
    try:
        conn = get_db()
        result["sync_run_id"] = sf_repo.record_sync_run(
            conn, SOURCE, result["started_at"], result["finished_at"], result["status"],
            inserted_count=result["inserted_count"],
            skipped_count=result["skipped_count"],
            collision_count=result["collision_count"],
            error_messages="\n".join(result["errors"]) or None,
        )
    except Exception as e:
        result["errors"].append(f"Could not record sync run: {type(e).__name__}: {e}")
        logger.exception("Could not record sync run")
    finally:
        if conn is not None:
            conn.close()

    try:
        run = record_ingestion_run(
            filename=f"{SOURCE}:{result['started_at'].isoformat(timespec='seconds')}",
            inserted_count=result["inserted_count"],
            skipped_count=result["skipped_count"],
        )
        result["ingestion_run_id"] = run["id"]
    except Exception as e:
        result["errors"].append(f"Could not record ingestion run: {type(e).__name__}: {e}")
        logger.exception("Could not record ingestion run")


def _serializable(result):
    out = dict(result)
    for key in ("started_at", "finished_at", "start_date", "end_date"):
        if out[key] is not None:
            out[key] = out[key].isoformat()
    return out
