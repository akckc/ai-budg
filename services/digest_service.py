"""Morning Telegram digest (DA v1.2 #2 cron-triggered, #4 sync failures loud).

build_morning_digest() is read-only and reuses the existing engines:
Safe-to-Spend and next-paycheck detection from telegram_bot_service (same
numbers as /summary), overdue and upcoming bills from the projection,
balances and drift from balance_service.

send_morning_digest() is what POST /jobs/morning-digest calls: it sends to
every TELEGRAM_CHAT_ID, records a digest_runs row, is idempotent per day,
and never raises.
"""
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from db import get_db
from repositories import digest_repository as digest_repo
from repositories import simplefin_repository as sf_repo
from services import telegram_bot_service as tg
from services.balance_service import get_starting_balance
from services.projection_service import calculate_two_week_projection

logger = logging.getLogger(__name__)

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

DUE_SOON_DAYS = 3                 # today plus the next two days
SINCE_FALLBACK_HOURS = 24         # "since last digest" when no digest has succeeded yet
TOP_OUTFLOWS = 3
DESCRIPTION_MAX = 28
DRIFT_THRESHOLD = 25.0
SYNC_STALE_HOURS = 36             # DA v1.2 #4 requires > 48h at the latest
SYNC_ERROR_MAX = 120
RESTAURANT_FUND_ACCOUNT = "360 Checking"


def _load_env():
    if _ENV_FILE.exists():
        load_dotenv(_ENV_FILE, override=False)


def get_tunnel_base_url():
    _load_env()
    return os.environ.get("TUNNEL_BASE_URL", "").strip().rstrip("/") or None


def escape_md(text) -> str:
    """Escape Telegram legacy-Markdown entity characters in free text.

    Legacy Markdown only allows escaping _ * ` [ (a backslash before any
    other character is shown literally).
    """
    text = str(text)
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def _short_date(d) -> str:
    return d.strftime("%b ") + str(d.day)


def _shorten(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _age(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 48:
        return f"{max(int(hours), 0)}h"
    return f"{int(hours // 24)}d"


# ---------------------------------------------------------------------------
# Sections: each returns a list of lines; an empty list omits the section.
# ---------------------------------------------------------------------------

def _section_safe_to_spend(projection, as_of):
    upcoming = tg.get_upcoming_bills(as_of, window_days=14)
    label, amount = tg.safe_to_spend_until(projection, tg.find_next_paycheck_date(upcoming))
    return [f"💵 {label}: *{tg._fmt(amount)}*"]


def _section_overdue(projection):
    return [
        tg.format_overdue_line({**item, "name": escape_md(item["name"])})
        for item in projection.overdue
    ]


def _section_due_soon(projection, as_of):
    end = as_of + timedelta(days=DUE_SOON_DAYS)
    lines = []
    for day in projection.timeline:
        if not as_of <= day.date < end:
            continue
        for event in day.events:
            if event.get("overdue") or event["amount"] >= 0:
                continue
            lines.append(f"  {tg._fmt_date(day.date)}  {escape_md(event['name'])}  {tg._fmt(event['amount'])}")
    return ["📅 Due next 3 days:"] + lines if lines else []


def _section_since_last_digest(conn, now):
    since = digest_repo.get_last_successful_digest_sent_at(conn, before=now)
    if since is None:
        since = now - timedelta(hours=SINCE_FALLBACK_HOURS)
    rows = digest_repo.get_transactions_created_between(conn, since, now)
    if not rows:
        return []
    outflows = [r for r in rows if r[2] < 0]
    total_out = -sum(r[2] for r in outflows)
    noun = "transaction" if len(rows) == 1 else "transactions"
    lines = [f"🧾 Since last digest: {len(rows)} {noun}, {tg._fmt(total_out)} out"]
    for txn_date, description, amount in sorted(outflows, key=lambda r: r[2])[:TOP_OUTFLOWS]:
        lines.append(
            f"  {_short_date(txn_date)}  {escape_md(_shorten(description, DESCRIPTION_MAX))}  {tg._fmt(amount)}"
        )
    return lines


def _section_uncategorized(conn):
    count = digest_repo.count_uncategorized_transactions(conn)
    if count <= 0:
        return []
    base = get_tunnel_base_url()
    link = f" → {escape_md(base + '/transactions?uncategorized=true')}" if base else ""
    return [f"🏷 Uncategorized: {count}{link}"]


def _section_restaurant_fund(balances):
    for line in balances["other_accounts"]:
        if line["account_name"] == RESTAURANT_FUND_ACCOUNT:
            return [f"🍽 Restaurant fund: {tg._fmt(line['balance'])}"]
    return []


def _section_drift(balances):
    lines = []
    for line in balances["per_account"]:
        drift = line["drift"]
        if drift is not None and abs(drift) > DRIFT_THRESHOLD:
            lines.append(
                f"🔄 Bank vs ledger drift ({escape_md(line['account_name'])}): {tg._fmt(drift)}"
            )
    return lines


def _section_sync_health(conn, now):
    latest = sf_repo.get_latest_sync_run(conn)
    last_ok = sf_repo.get_last_successful_sync(conn)
    problems = []
    if latest is not None and latest["status"] != "success":
        when = latest["finished_at"] or latest["started_at"]
        problems.append(f"{latest['status']} {_age(now - when)} ago" if when else latest["status"])
    if last_ok is None:
        problems.append("no successful sync yet")
    else:
        age = now - (last_ok["finished_at"] or last_ok["started_at"])
        if age > timedelta(hours=SYNC_STALE_HOURS):
            problems.append(f"last success {_age(age)} ago")
    if not problems:
        return []
    error = ""
    if latest is not None and latest["status"] != "success" and latest["error_messages"]:
        first = latest["error_messages"].strip().splitlines()[0]
        error = ", " + escape_md(_shorten(first, SYNC_ERROR_MAX))
    return [f"❗ Sync: {'; '.join(problems)}{error}"]


def build_morning_digest(as_of=None, now=None) -> str:
    """Telegram-Markdown digest. Read-only. A section that fails is reported
    in one line instead of breaking the whole digest."""
    as_of = as_of or date.today()
    now = now or datetime.now()
    lines = []

    def add(name, fn, *args):
        try:
            lines.extend(fn(*args))
        except Exception as exc:
            logger.exception("Digest section %s failed", name)
            lines.append(f"❗ {name} unavailable: {escape_md(type(exc).__name__)}")

    projection = calculate_two_week_projection(as_of_date=as_of)
    balances = get_starting_balance()

    add("Safe to spend", _section_safe_to_spend, projection, as_of)
    add("Overdue", _section_overdue, projection)
    add("Due soon", _section_due_soon, projection, as_of)
    conn = get_db()
    try:
        add("Since last digest", _section_since_last_digest, conn, now)
        add("Uncategorized", _section_uncategorized, conn)
        add("Restaurant fund", _section_restaurant_fund, balances)
        add("Drift", _section_drift, balances)
        add("Sync", _section_sync_health, conn, now)
    finally:
        conn.close()
    return "\n".join(lines)


def send_morning_digest(force=False, as_of=None, now=None) -> dict:
    """Build, send to every TELEGRAM_CHAT_ID, record digest_runs. Never raises."""
    as_of = as_of or date.today()
    now = now or datetime.now()
    result = {"status": None, "digest_date": as_of.isoformat(), "recipients": 0,
              "errors": [], "digest_run_id": None}
    try:
        _load_env()
        conn = get_db()
        try:
            already = digest_repo.has_successful_digest_for_date(conn, as_of)
        finally:
            conn.close()
        if already and not force:
            result["status"] = "already_sent"
            return result

        text = build_morning_digest(as_of=as_of, now=now)
        chat_ids = tg.get_chat_ids()
        if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
            result["errors"].append("TELEGRAM_BOT_TOKEN is not set")
        elif not chat_ids:
            result["errors"].append("TELEGRAM_CHAT_ID is not set")
        else:
            for chat_id in chat_ids:
                try:
                    tg.send_message(chat_id, text)
                    result["recipients"] += 1
                except Exception as exc:
                    logger.exception("Digest send failed for chat %s", chat_id)
                    result["errors"].append(f"chat {chat_id}: {type(exc).__name__}: {exc}")

        if result["recipients"] and not result["errors"]:
            result["status"] = "success"
        elif result["recipients"]:
            result["status"] = "partial"
        else:
            result["status"] = "error"
    except Exception as exc:
        logger.exception("Morning digest failed")
        result["status"] = "error"
        result["errors"].append(f"Digest failed: {type(exc).__name__}: {exc}")

    try:
        conn = get_db()
        try:
            result["digest_run_id"] = digest_repo.record_digest_run(
                conn, now, as_of, result["recipients"], result["status"],
                "\n".join(result["errors"]) or None,
            )
        finally:
            conn.close()
    except Exception as exc:
        logger.exception("Recording digest run failed")
        result["errors"].append(f"Recording digest run failed: {type(exc).__name__}: {exc}")
    return result
