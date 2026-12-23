# bot/commands/schedule.py
import asyncio
from datetime import datetime, timezone

from telegram import Update
from telegram.ext import ContextTypes

from config import ALERT_STATE
from bot.registry import command
from bot.messaging import reply_md, reply_photo_md
from charts.schedule import generate_schedule_chart
from strategies import STRATEGIES, active_strategies
from utils.schedule import parse_schedule


@command("schedule", "Strategy Schedule vs Sessions (Chart)", icon="🗓️", group="Market Analysis", order=6)
async def schedule_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        entries = parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))
    except ValueError as e:
        await update.effective_message.reply_text(f"❌ Invalid schedule: {e}")
        return

    note = ""
    if not entries:                                  # schedule off -> active_strategy runs 24h
        active = ALERT_STATE.get("active_strategy")
        if active in STRATEGIES:
            entries = [(active, 0.0, 24.0)]
        note = "\nSchedule is off."

    now = datetime.now(timezone.utc)
    running = ", ".join(f"`{s.key}`" for s in active_strategies(now)) or "none"
    caption = (f"🗓️ **Active now:** {running}{note}\n"
               f"#1 = highest priority. Edit with `/set schedule key:start-end ...` (UTC).")

    chart = await asyncio.to_thread(generate_schedule_chart, entries, now, set(STRATEGIES))
    if chart:
        await reply_photo_md(update.effective_message, chart, caption)
    else:
        await reply_md(update.effective_message, caption)