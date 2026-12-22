"""
Telegram bot for 50/30/20 budget HITL confirmation.

Two entry points:
  notify_pending(rows, conn)  — fire-and-forget async function; called by pipeline.py.
                                Creates a short-lived Bot; does NOT start long-polling.
  main()                      — starts the full Application with long-polling.
                                Used by finance-telegram-bot.service.
"""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime

from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from telegram.error import TelegramError

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BUCKETS = ["Needs", "Wants", "Savings-Debt"]
BUCKET_ABBREV = {"Needs": "N", "Wants": "W", "Savings-Debt": "S"}
ABBREV_BUCKET = {v: k for k, v in BUCKET_ABBREV.items()}

# callback_data format: "c:{pending_id}:{abbrev}"  max 11 bytes — within 64-byte Telegram limit
def _make_keyboard(pending_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Needs",        callback_data=f"c:{pending_id}:N"),
        InlineKeyboardButton(f"🛍 Wants",         callback_data=f"c:{pending_id}:W"),
        InlineKeyboardButton(f"💰 Savings/Debt",  callback_data=f"c:{pending_id}:S"),
    ]])


def _format_message(row: dict) -> str:
    occurred = row.get("occurred_at", "")[:16].replace("T", " ")
    amount_fmt = f"{float(row['amount']):,.0f}"
    suggested = row.get("suggested_cat") or "unknown"
    confidence = row.get("confidence")
    conf_str = f" ({confidence:.0%} confidence)" if confidence else ""

    return (
        f"💳 *New Transaction — Needs your category:*\n\n"
        f"🏦 Bank:    {row['bank']}\n"
        f"🛍 Merchant: {row['merchant_raw']}\n"
        f"💰 Amount:  {amount_fmt} {row['currency']}\n"
        f"📅 Date:    {occurred}\n"
        f"🤔 Suggested: {suggested}{conf_str}\n\n"
        f"Which budget bucket does this belong to?"
    )


async def notify_pending(pending_rows: list[dict], conn: sqlite3.Connection) -> None:
    """
    Fire-and-forget: send one Telegram message per pending row.
    Records sent message IDs in telegram_sent to prevent duplicate sends.
    Called by pipeline.py — does NOT start long-polling.
    """
    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logger.warning("TELEGRAM_TOKEN or TELEGRAM_CHAT_ID not set — skipping notifications")
        return

    bot = Bot(token=token)
    sent_count = 0

    for row in pending_rows:
        pending_id = row["id"]
        try:
            msg = await bot.send_message(
                chat_id=chat_id,
                text=_format_message(row),
                parse_mode="Markdown",
                reply_markup=_make_keyboard(pending_id),
            )
            conn.execute(
                "INSERT OR IGNORE INTO telegram_sent (pending_id, message_id, chat_id) VALUES (?, ?, ?)",
                (pending_id, msg.message_id, str(chat_id)),
            )
            conn.commit()
            sent_count += 1
        except TelegramError as exc:
            logger.warning("Failed to send Telegram message for pending_id=%d: %s", pending_id, exc)

    logger.info("notify_pending: sent %d/%d messages", sent_count, len(pending_rows))


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Parse callback_data ("c:{pending_id}:{abbrev}"), resolve bucket,
    update transactions.budget_bucket, resolve pending row, refresh monthly summary.
    """
    query = update.callback_query
    if not query or not query.data:
        return

    await query.answer()

    parts = query.data.split(":")
    if len(parts) != 3 or parts[0] != "c":
        logger.warning("Unexpected callback_data: %s", query.data)
        return

    try:
        pending_id = int(parts[1])
        bucket = ABBREV_BUCKET.get(parts[2])
        if not bucket:
            await query.edit_message_text("❌ Unknown bucket abbreviation.")
            return
    except (ValueError, KeyError):
        await query.edit_message_text("❌ Could not parse callback data.")
        return

    from db import get_conn
    from budget import refresh_monthly_summary

    conn = get_conn()
    try:
        # Look up the pending row — check status explicitly
        row = conn.execute(
            "SELECT tx_dedup_key, merchant_raw, status FROM pending_categorizations WHERE id = ?",
            (pending_id,),
        ).fetchone()

        if not row:
            await query.edit_message_text("⚠️ Transaction not found.")
            return

        if row["status"] == "resolved":
            # Already confirmed (via Streamlit or a prior tap) — just remove the buttons
            await query.edit_message_text(
                f"✅ _{row['merchant_raw']}_ was already confirmed.",
                parse_mode="Markdown",
            )
            return

        # Update the transaction's budget_bucket
        conn.execute(
            "UPDATE transactions SET budget_bucket = ?, category_source = 'telegram' WHERE dedup_key = ?",
            (bucket, row["tx_dedup_key"]),
        )
        # Mark pending row as resolved
        conn.execute(
            "UPDATE pending_categorizations SET status = 'resolved' WHERE id = ?",
            (pending_id,),
        )
        conn.commit()

        refresh_monthly_summary(conn)

        await query.edit_message_text(
            f"✅ Saved *{row['merchant_raw']}* as *{bucket}*",
            parse_mode="Markdown",
        )
        logger.info("Confirmed pending_id=%d → bucket=%s", pending_id, bucket)

    except Exception as exc:
        logger.error("Error handling callback for pending_id=%d: %s", pending_id, exc)
        await query.answer(text="❌ Error saving — please try again.", show_alert=True)
    finally:
        conn.close()


async def poll_pending(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    JobQueue job run every 5 minutes.
    Sends notifications ONLY for rows created in the last 25 hours that have
    not yet been sent. This prevents the bot from re-notifying old unresolved
    rows on every tick — those are visible in /status and confirmable via Streamlit.
    """
    from db import get_conn

    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not chat_id:
        return

    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT p.id, p.tx_dedup_key, p.bank, p.amount, p.currency,
                   p.occurred_at, p.merchant_raw, p.suggested_cat, p.confidence
            FROM pending_categorizations p
            LEFT JOIN telegram_sent ts ON ts.pending_id = p.id
            WHERE p.status = 'pending'
              AND ts.pending_id IS NULL
              AND p.created_at >= datetime('now', '-25 hours')
            ORDER BY p.id ASC
            """
        ).fetchall()

        if not rows:
            return

        rows_as_dicts = [dict(row) for row in rows]
        await notify_pending(rows_as_dicts, conn)
    finally:
        conn.close()


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/status — pending list with IDs + last pipeline run timestamp."""
    from db import get_conn

    conn = get_conn()
    try:
        pending_rows = conn.execute(
            """
            SELECT id, merchant_raw, amount, currency, occurred_at, suggested_cat, confidence
            FROM pending_categorizations
            WHERE status = 'pending'
            ORDER BY id ASC
            """
        ).fetchall()

        last_run_row = conn.execute(
            "SELECT value FROM sync_state WHERE key = 'last_since_date'"
        ).fetchone()
        last_run = last_run_row["value"] if last_run_row else "never"

        if not pending_rows:
            body = "✅ No pending confirmations."
        else:
            lines = []
            for row in pending_rows:
                amt = f"{float(row['amount']):,.0f} {row['currency']}"
                date = row["occurred_at"][:10]
                suggestion = f" → _{row['suggested_cat']}_" if row["suggested_cat"] else ""
                lines.append(f"• `#{row['id']}` {row['merchant_raw']} {amt} ({date}){suggestion}")
            body = "\n".join(lines)

        await update.message.reply_text(
            f"📊 *Finance Agent Status*\n\n"
            f"⏳ Pending ({len(pending_rows)}):\n{body}\n\n"
            f"🔄 Last pipeline sync: {last_run}\n\n"
            f"_Use /skip <id> to dismiss a row without categorising it._",
            parse_mode="Markdown",
        )
    finally:
        conn.close()


async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/skip <id> — mark a pending row as skipped."""
    from db import get_conn

    if not context.args:
        await update.message.reply_text("Usage: /skip <pending_id>")
        return

    try:
        pending_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Invalid id — must be an integer.")
        return

    conn = get_conn()
    try:
        result = conn.execute(
            "UPDATE pending_categorizations SET status = 'skipped' WHERE id = ? AND status = 'pending'",
            (pending_id,),
        )
        conn.commit()
        if result.rowcount:
            await update.message.reply_text(f"⏭ Skipped pending row #{pending_id}.")
        else:
            await update.message.reply_text(f"⚠️ Row #{pending_id} not found or already resolved.")
    finally:
        conn.close()


async def startup_notify(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Runs once at bot startup. Sends confirmation messages for ALL pending rows
    that have not yet been sent, regardless of age.

    Uses transactions.budget_bucket = 'Pending' as the source of truth rather
    than pending_categorizations alone — this catches transactions that were
    marked Pending in the transactions table but whose pending_categorizations
    row is missing, was cleaned up, or predates the current schema.
    """
    from db import get_conn

    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not chat_id:
        return

    conn = get_conn()
    try:
        # Ensure every transaction with budget_bucket='Pending' has a matching
        # pending_categorizations row. Backfill any that are missing.
        conn.execute(
            """
            INSERT OR IGNORE INTO pending_categorizations
                (tx_dedup_key, bank, amount, currency, occurred_at, merchant_raw)
            SELECT t.dedup_key, t.bank, t.amount, t.currency, t.occurred_at, t.merchant_raw
            FROM transactions t
            WHERE t.budget_bucket = 'Pending'
              AND NOT EXISTS (
                SELECT 1 FROM pending_categorizations p
                WHERE p.tx_dedup_key = t.dedup_key
              )
            """
        )
        conn.commit()

        # Now send all pending rows not yet in telegram_sent
        rows = conn.execute(
            """
            SELECT p.id, p.tx_dedup_key, p.bank, p.amount, p.currency,
                   p.occurred_at, p.merchant_raw, p.suggested_cat, p.confidence
            FROM pending_categorizations p
            LEFT JOIN telegram_sent ts ON ts.pending_id = p.id
            WHERE p.status = 'pending'
              AND ts.pending_id IS NULL
            ORDER BY p.id ASC
            """
        ).fetchall()

        if not rows:
            logger.info("startup_notify: no pending rows to send")
            return

        logger.info("startup_notify: sending %d pending row(s)", len(rows))
        rows_as_dicts = [dict(row) for row in rows]
        await notify_pending(rows_as_dicts, conn)
    finally:
        conn.close()


def main() -> None:
    """Entry point for finance-telegram-bot.service. Starts long-polling Application."""
    token = os.getenv("TELEGRAM_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_TOKEN is not set in .env")

    app = Application.builder().token(token).build()
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("skip", cmd_skip))

    # On startup: send all unsent pending rows (full backlog, no age filter)
    app.job_queue.run_once(startup_notify, when=3)

    # Every 5 min: catch new pending rows from the most recent pipeline run
    app.job_queue.run_repeating(poll_pending, interval=300, first=60)

    logger.info("Starting Telegram bot (long-polling)…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
