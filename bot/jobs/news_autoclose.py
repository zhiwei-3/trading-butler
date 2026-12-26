# bot/jobs/news_autoclose.py
"""Flattens the bot's positions shortly before HIGH impact news. Runs even with the scanner off."""

import asyncio
import logging

from telegram.ext import ContextTypes

from config import ALERT_STATE, USER_ID
from bot.registry import job
from bot.messaging import send_text, md_safe
from core.execution import close_all_managed
from core.execution.positions import fetch_managed
from core.news_engine import high_impact_within
from utils.logkit import trade_event

_last_message = None        # avoids repeating the same report every 30 s


@job("news_autoclose", interval=30, first=5)
async def news_autoclose_job(context: ContextTypes.DEFAULT_TYPE):
    global _last_message
    if not ALERT_STATE.get("news_autoclose_enabled", True):
        return

    feed_ok, event = await high_impact_within(ALERT_STATE["news_autoclose_mins_before"])
    if feed_ok and not event:
        _last_message = None
        return

    positions = await asyncio.to_thread(fetch_managed)
    if positions == []:
        return                                  # confirmed flat (None means the query failed)

    if not feed_ok:
        message = ("⚠️ **News calendar unavailable.** Auto-close can't check for releases "
                   "while you have an open position (or MT5 can't confirm you're flat).")
    elif positions is None:
        message = (f"🚨 **Auto-close can't query MT5** before {md_safe(event)}. "
                   "Check your positions manually.")
    else:
        results = await asyncio.to_thread(close_all_managed)     # bot's magic number only
        trade_event("news.autoclose", logging.WARNING, news=event, results="; ".join(results))
        message = (f"📰 **Auto-close before news:** {md_safe(event)}\n"
                   + "\n".join(f"• {md_safe(r)}" for r in results))

    chat_id = context.job.chat_id or USER_ID
    if chat_id and message != _last_message:
        _last_message = message
        await send_text(context.bot, chat_id, message)