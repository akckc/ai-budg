"""SimpleFIN account mapping: data for the mapping page + validated saves."""
from datetime import date, timedelta

from db import get_db
from repositories import simplefin_repository as sf_repo
from repositories.accounts_repository import create_account
from services import simplefin_client

ACCOUNT_TYPES = ("checking", "savings", "credit")
NEW_TARGET = "new"


def _default_sync_start(account_id, max_dates, today):
    """Existing account: day after its newest ledger transaction (today if none)."""
    last = max_dates.get(account_id)
    return last + timedelta(days=1) if last else today


def get_mapping_page(today=None):
    """One live SimpleFIN fetch (balances only) + current mapping state."""
    today = today or date.today()
    fetch_error = None
    sf_accounts, sf_errors = [], []
    try:
        response = simplefin_client.fetch_accounts(
            today - timedelta(days=1), today, balances_only=True
        )
        sf_accounts, sf_errors = response.accounts, response.errors
    except simplefin_client.SimpleFINError as e:
        fetch_error = str(e)

    conn = get_db()
    try:
        accounts = sf_repo.list_accounts_with_mapping(conn)
        max_dates = sf_repo.get_max_transaction_date_by_account(conn)
    finally:
        conn.close()

    budget_accounts = [
        {**a, "default_sync_start": _default_sync_start(a["id"], max_dates, today)}
        for a in accounts
    ]
    by_sf_id = {a["simplefin_account_id"]: a for a in budget_accounts if a["simplefin_account_id"]}

    rows = []
    for sf in sf_accounts:
        mapped = by_sf_id.get(sf.id)
        rows.append({
            "sf": sf,
            "mapped": mapped,
            "selected_target": mapped["id"] if mapped else NEW_TARGET,
            "sync_start_date": (mapped["sync_start_date"] or mapped["default_sync_start"]) if mapped else today,
            "include_checked": bool(mapped and mapped["include_in_safe_to_spend"]),
        })

    returned = {sf.id for sf in sf_accounts}
    stale = [a for a in budget_accounts
             if a["simplefin_account_id"] and a["simplefin_account_id"] not in returned]

    return {
        "rows": rows,
        "budget_accounts": budget_accounts,
        "stale_mappings": stale if not fetch_error else [],
        "account_types": ACCOUNT_TYPES,
        "new_target": NEW_TARGET,
        "today": today,
        "fetch_error": fetch_error,
        "sf_errors": sf_errors,
    }


def save_mapping(*, sf_account_id, target, sync_start_date, include_in_safe_to_spend,
                 new_name=None, new_account_type=None, institution=None, today=None):
    """Validate and save one mapping. Returns {"ok", "error", "account"}.

    target is an existing account id or "new" (creates an account named
    new_name of new_account_type). If another account was mapped to this
    SimpleFIN account, its mapping is cleared (one-to-one).
    """
    today = today or date.today()
    sf_account_id = (sf_account_id or "").strip()
    if not sf_account_id:
        return _fail("Missing SimpleFIN account id.")

    try:
        start = date.fromisoformat((sync_start_date or "").strip())
    except ValueError:
        return _fail("Sync start date must be a valid date (YYYY-MM-DD).")
    if start > today:
        return _fail("Sync start date cannot be in the future.")

    target = (target or "").strip()
    creating = target == NEW_TARGET
    if creating:
        name = (new_name or "").strip()
        if not name:
            return _fail("New account name is required.")
        if new_account_type not in ACCOUNT_TYPES:
            return _fail(f"Account type must be one of: {', '.join(ACCOUNT_TYPES)}.")
    else:
        try:
            target_id = int(target)
        except ValueError:
            return _fail("Choose an existing account or 'Create new'.")

    conn = get_db()
    try:
        accounts = {a["id"]: a for a in sf_repo.list_accounts_with_mapping(conn)}
        if creating:
            if any(a["account_name"].lower() == name.lower() for a in accounts.values()):
                return _fail(f"An account named '{name}' already exists; map to it instead.")
        else:
            target_acct = accounts.get(target_id)
            if target_acct is None:
                return _fail("Selected account does not exist.")
            other = target_acct["simplefin_account_id"]
            if other and other != sf_account_id:
                return _fail(
                    f"'{target_acct['account_name']}' is already mapped to another SimpleFIN account."
                )

        conn.execute("BEGIN TRANSACTION")
        try:
            if creating:
                target_id = create_account(conn, name, new_account_type, (institution or "").strip() or None)
            # One-to-one: clear any other account currently holding this SimpleFIN id.
            for a in accounts.values():
                if a["simplefin_account_id"] == sf_account_id and a["id"] != target_id:
                    sf_repo.set_account_mapping(conn, a["id"], None, None, a["include_in_safe_to_spend"])
            sf_repo.set_account_mapping(conn, target_id, sf_account_id, start, bool(include_in_safe_to_spend))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")  # explicit BEGIN above
            raise

        saved = next(a for a in sf_repo.list_accounts_with_mapping(conn) if a["id"] == target_id)
    finally:
        conn.close()

    return {"ok": True, "error": None, "created": creating, "account": _jsonable(saved)}


def _fail(message):
    return {"ok": False, "error": message, "created": False, "account": None}


def _jsonable(account):
    out = dict(account)
    if out.get("sync_start_date") is not None:
        out["sync_start_date"] = out["sync_start_date"].isoformat()
    return out
