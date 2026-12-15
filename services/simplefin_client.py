"""SimpleFIN Bridge HTTP client. Pure HTTP + parsing: no DB access.

The access URL (SIMPLEFIN_ACCESS_URL) embeds credentials as
``https://user:pass@host/path``. They are split out and sent as HTTP basic
auth. The URL and credentials are never logged or included in exceptions.
"""
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit, urlunsplit

import requests
from dotenv import load_dotenv

from models.simplefin_dto import (
    SimpleFINAccount,
    SimpleFINAccountsResponse,
    SimpleFINTransaction,
)

ENV_VAR = "SIMPLEFIN_ACCESS_URL"
# The first request of the day can take well over 30 s while SimpleFIN Bridge refreshes
# data from the banks (6:30 sync timed out at 30 s on 2026-12-14 and -15; daytime runs take ~2 s).
TIMEOUT_SECONDS = 120
# A timeout or connection error is retried this many times, after RETRY_DELAY_SECONDS.
# By then the Bridge has usually finished its refresh and answers quickly.
RETRIES = 1
RETRY_DELAY_SECONDS = 60
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class SimpleFINError(Exception):
    """Base error. Messages never contain the access URL or credentials."""


class SimpleFINConfigError(SimpleFINError):
    pass


class SimpleFINRequestError(SimpleFINError):
    pass


# -----------------------------
# Configuration
# -----------------------------

def _get_access_url() -> str:
    if _ENV_FILE.exists():
        load_dotenv(_ENV_FILE, override=False)
    url = os.environ.get(ENV_VAR, "").strip()
    if not url:
        raise SimpleFINConfigError(
            f"{ENV_VAR} is not set. Add it to the environment or to .env "
            "(format: https://user:pass@host/path)."
        )
    return url


def _split_credentials(access_url: str):
    """Return (base_url_without_credentials, (username, password))."""
    parts = urlsplit(access_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SimpleFINConfigError(f"{ENV_VAR} is not a valid http(s) URL.")
    if parts.username is None or parts.password is None:
        raise SimpleFINConfigError(f"{ENV_VAR} does not contain user:pass credentials.")
    netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
    base = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    return base, (unquote(parts.username), unquote(parts.password))


# -----------------------------
# Parsing
# -----------------------------

def _to_unix(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _utc_datetime(ts) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).replace(tzinfo=None)


def _opt_float(value) -> Optional[float]:
    if value is None or value == "":
        return None
    return float(value)


def _error_text(err) -> str:
    # Protocol v1 uses plain strings; newer servers send objects in "errlist".
    if isinstance(err, dict):
        return str(err.get("msg") or err.get("message") or err.get("code") or err)
    return str(err)


def _parse_transaction(raw: dict) -> SimpleFINTransaction:
    posted_ts = int(raw.get("posted") or 0)
    pending = bool(raw.get("pending")) or posted_ts == 0
    return SimpleFINTransaction(
        id=str(raw["id"]),
        posted=_utc_datetime(posted_ts).date() if posted_ts else None,
        amount=float(raw["amount"]),
        description=raw.get("description") or "",
        payee=raw.get("payee"),
        memo=raw.get("memo"),
        pending=pending,
    )


def parse_accounts_response(payload: dict, include_pending: bool = False) -> SimpleFINAccountsResponse:
    """Convert a SimpleFIN /accounts JSON payload into DTOs.

    Pending transactions are dropped unless include_pending is True.
    """
    org_by_conn = {
        c.get("conn_id"): c.get("name") or c.get("org_name")
        for c in payload.get("connections") or []
    }
    errors = [_error_text(e) for e in (payload.get("errors") or [])]
    errors += [_error_text(e) for e in (payload.get("errlist") or [])]

    accounts = []
    for raw in payload.get("accounts") or []:
        org = raw.get("org") or {}
        txns = [_parse_transaction(t) for t in raw.get("transactions") or []]
        if not include_pending:
            txns = [t for t in txns if not t.pending]
        accounts.append(SimpleFINAccount(
            id=str(raw["id"]),
            name=raw.get("name") or "",
            org_name=org.get("name") or org_by_conn.get(raw.get("conn_id")),
            balance=float(raw["balance"]),
            available_balance=_opt_float(raw.get("available-balance")),
            balance_date=_utc_datetime(raw["balance-date"]),
            transactions=txns,
        ))
    return SimpleFINAccountsResponse(accounts=accounts, errors=errors)


# -----------------------------
# HTTP
# -----------------------------

def fetch_accounts(start_date: date, end_date: date, include_pending: bool = False,
                   balances_only: bool = False) -> SimpleFINAccountsResponse:
    """GET {access_url}/accounts for start_date..end_date (both inclusive).

    SimpleFIN's end-date is exclusive, so midnight UTC of the day after
    end_date is sent. balances_only=True asks the server to omit
    transactions (protocol "balances-only=1").
    """
    base, auth = _split_credentials(_get_access_url())
    params = {
        "start-date": _to_unix(start_date),
        "end-date": _to_unix(end_date + timedelta(days=1)),
    }
    if include_pending:
        params["pending"] = 1
    if balances_only:
        params["balances-only"] = 1

    attempt = 0
    while True:
        try:
            resp = requests.get(f"{base}/accounts", params=params, auth=auth, timeout=TIMEOUT_SECONDS)
            break
        except (requests.Timeout, requests.ConnectionError) as e:
            if attempt < RETRIES:
                attempt += 1
                time.sleep(RETRY_DELAY_SECONDS)
                continue
            # Exception text from requests/urllib3 can include the URL: drop it.
            raise SimpleFINRequestError(
                f"SimpleFIN request failed ({type(e).__name__}, after {attempt + 1} attempts)."
            ) from None
        except requests.RequestException as e:
            raise SimpleFINRequestError(f"SimpleFIN request failed ({type(e).__name__}).") from None

    if resp.status_code == 403:
        raise SimpleFINRequestError(
            "SimpleFIN returned 403 Forbidden: the access URL may be revoked or invalid."
        )
    if resp.status_code == 402:
        raise SimpleFINRequestError("SimpleFIN returned 402 Payment Required.")
    if resp.status_code != 200:
        raise SimpleFINRequestError(f"SimpleFIN returned HTTP {resp.status_code}.")

    try:
        payload = resp.json()
    except ValueError:
        raise SimpleFINRequestError("SimpleFIN response was not valid JSON.") from None

    return parse_accounts_response(payload, include_pending=include_pending)
