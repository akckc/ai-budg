import asyncio
import logging
import os
from datetime import date

from telegram import Bot, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes

from db import get_db
from services.balance_service import filter_in_scope_events
from services.forecast_service import get_active_recurring_events, get_occurrences_in_window
from services.projection_service import calculate_two_week_projection

logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt(amount: float) -> str:
    """Format a dollar amount: $1,234.56 or -$234.56."""
    if amount < 0:
        return f"-${abs(amount):,.2f}"
    return f"${amount:,.2f}"


def _fmt_date(d) -> str:
    """'Mon Apr 21' — cross-platform (no %-d)."""
    return d.strftime("%a %b ") + str(d.day)


PAYCHECK_THRESHOLD = 1500


def get_upcoming_bills(today: date, window_days: int = 14) -> list:
    """(date, name, amount) for in-scope recurring events in the window, sorted.

    Scoped to Safe-to-Spend accounts, same as the projection (DA v1.2 #5).
    Opens and closes its own connection.
    """
    upcoming = []
    conn = get_db()
    try:
        events = get_active_recurring_events(conn)
    finally:
        conn.close()
    for event in filter_in_scope_events(events):
        for occ in get_occurrences_in_window(event, today, window_days=window_days):
            upcoming.append((occ, event['name'], event['amount']))
    upcoming.sort(key=lambda x: x[0])
    return upcoming


def find_next_paycheck_date(upcoming: list):
    """First upcoming occurrence with amount > PAYCHECK_THRESHOLD, or None."""
    return next(
        (occ_date for occ_date, name, amount in upcoming if amount > PAYCHECK_THRESHOLD),
        None
    )


def safe_to_spend_until(projection, next_paycheck_date):
    """(label, amount) for the Safe-to-Spend line, shared by /summary and the digest.

    With a next paycheck: the projected balance on the last day before it.
    Without one: the projection's 14-day safe_to_spend.
    """
    if next_paycheck_date:
        pre_pay = [dp for dp in projection.timeline if dp.date < next_paycheck_date]
        amount = pre_pay[-1].projected_balance if pre_pay else projection.starting_balance
        return f"Safe to spend until {_fmt_date(next_paycheck_date)}", amount
    return "Safe to spend (14-day window)", projection.safe_to_spend


def get_chat_ids() -> list:
    """Chat ids from TELEGRAM_CHAT_ID (comma-separated), read at call time."""
    raw = os.environ.get("TELEGRAM_CHAT_ID", "")
    return [cid.strip() for cid in raw.split(",") if cid.strip()]


def send_message(chat_id, text: str) -> None:
    """Send one Markdown message outside the bot's polling loop (e.g. a cron job).

    Runs its own short-lived event loop, so call it from a worker thread,
    not from inside a running loop. If Telegram rejects the Markdown, the
    message is re-sent as plain text rather than lost. Raises on any other
    failure.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    async def _send():
        async with Bot(token) as bot:
            try:
                await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.MARKDOWN)
            except BadRequest as exc:
                if "parse" not in str(exc).lower():
                    raise
                logger.warning("Telegram rejected Markdown (%s); re-sending as plain text", exc)
                await bot.send_message(chat_id=chat_id, text=text)

    asyncio.run(_send())


def format_overdue_line(item: dict) -> str:
    """'⚠ overdue: Mortgage $1,604.00 (due Dec 12)' for a projection overdue item."""
    amount = item['amount']
    shown = _fmt(abs(amount)) if amount < 0 else f"+{_fmt(amount)}"
    due = item['due_date'].strftime("%b ") + str(item['due_date'].day)
    return f"⚠ overdue: {item['name']} {shown} (due {due})"


def _allowed(update: Update) -> bool:
    """Return True if the message is from a permitted chat (or no restriction set)."""
    if not TELEGRAM_CHAT_ID:
        return True
    allowed_ids = [cid.strip() for cid in TELEGRAM_CHAT_ID.split(",")]
    return str(update.effective_chat.id) in allowed_ids


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    await update.message.reply_text(
        "Budget Bot is running.\n\n"
        "/summary — 14-day forecast with upcoming bills and safe-to-spend\n"
        "/digest — this morning's digest"
    )


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return

    try:
        projection = calculate_two_week_projection()
    except Exception as exc:
        logger.exception("Projection failed")
        await update.message.reply_text(f"Error fetching forecast: {exc}")
        return

    # Upcoming bills from in-scope recurring events (same scope as the projection)
    upcoming = get_upcoming_bills(date.today(), window_days=14)
    next_paycheck_date = find_next_paycheck_date(upcoming)

    sts_label, sts_amount = safe_to_spend_until(projection, next_paycheck_date)

    lines = [
        "*💰 Budget Summary*",
        "",
        f"*Balance:* {_fmt(projection.starting_balance)}",
        f"*{sts_label}:* {_fmt(sts_amount)}",
        "",
        "*Upcoming — next 14 days:*",
    ]

    for item in projection.overdue:
        lines.append(f"  {format_overdue_line(item)}")

    if upcoming:
        for occ_date, name, amount in upcoming:
            lines.append(f"  {_fmt_date(occ_date)}  {name}  {_fmt(amount)}")
    elif not projection.overdue:
        lines.append("  None scheduled")

    end_balance = (
        projection.timeline[-1].projected_balance
        if projection.timeline
        else projection.starting_balance
    )
    lines += [
        "",
        f"*Projected balance* ({_fmt_date(projection.end_date)}):  {_fmt(end_balance)}",
    ]

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_digest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply with the morning digest to the requesting chat only (no digest_run)."""
    if not _allowed(update):
        return
    from services.digest_service import build_morning_digest   # avoid import cycle
    try:
        text = build_morning_digest()
    except Exception as exc:
        logger.exception("Digest build failed")
        await update.message.reply_text(f"Error building digest: {exc}")
        return
    try:
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)
    except BadRequest as exc:
        if "parse" not in str(exc).lower():
            raise
        await update.message.reply_text(text)


# ---------------------------------------------------------------------------
# Entry point (called from a daemon thread)
# ---------------------------------------------------------------------------

def start_bot() -> None:
    """Drive the bot manually via asyncio — safe to call from a non-main thread."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        logger.warning("TELEGRAM_BOT_TOKEN not set — Telegram bot disabled.")
        return

    async def run() -> None:
        try:
            application = ApplicationBuilder().token(token).build()
            application.add_handler(CommandHandler("start", cmd_start))
            application.add_handler(CommandHandler("summary", cmd_summary))
            application.add_handler(CommandHandler("digest", cmd_digest))

            async with application:
                await application.initialize()
                await application.start()
                await application.updater.start_polling(drop_pending_updates=True)
                logger.info("Telegram bot polling started.")
                while True:
                    await asyncio.sleep(60)
        except Exception as e:
            logger.exception(f"Bot run() raised an exception: {e}")
            raise

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    while True:
        try:
            loop.run_until_complete(run())
        except Exception as e:
            logger.exception(f"Bot crashed, restarting in 10 seconds: {e}")
            loop.run_until_complete(asyncio.sleep(10))
