# bot/jobs/health.py
"""Bot heartbeat ping and MT5 connection watchdog."""

import asyncio
import logging
from datetime import datetime, timezone

from telegram.ext import ContextTypes

from config import ALERT_STATE
from bot.registry import job
from bot.messaging import send_text
from bot.jobs.status import build_status_snapshot
from core.mt5 import check_mt5_alive
from utils.logkit import system


@job("heartbeat_ping", interval=lambda: ALERT_STATE["heartbeat_interval_hours"] * 3600, first=10,
     enabled=lambda: ALERT_STATE.get("heartbeat_enabled", False))
async def heartbeat_job(context: ContextTypes.DEFAULT_TYPE):
    if not ALERT_STATE.get("heartbeat_enabled"):
        return
    chat_id = context.job.chat_id
    if not chat_id:
        return
    snapshot = await build_status_snapshot()
    ALERT_STATE["last_heartbeat_at"] = datetime.now(timezone.utc)
    await send_text(context.bot, chat_id, f"💓 **HEARTBEAT — BOT IS ALIVE**\n\n{snapshot}")


@job("mt5_watchdog", interval=90, first=15)
async def mt5_watchdog_job(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.chat_id
    if not chat_id:
        return
    mt5_ok = await asyncio.to_thread(check_mt5_alive)
    was_ok = ALERT_STATE["mt5_connected"]

    if mt5_ok:
        ALERT_STATE["consecutive_mt5_failures"] = 0
        if not was_ok:
            ALERT_STATE["mt5_connected"] = True
            system("mt5.restored")
            await send_text(context.bot, chat_id,
                            "✅ **MT5 CONNECTION RESTORED**\n\nThe bot has reconnected to MT5. Scanning and signals have resumed.")
        return

    ALERT_STATE["consecutive_mt5_failures"] += 1
    if was_ok and ALERT_STATE["consecutive_mt5_failures"] >= 2:
        ALERT_STATE["mt5_connected"] = False
        system("mt5.lost", logging.ERROR, failures=ALERT_STATE["consecutive_mt5_failures"])
        await send_text(context.bot, chat_id,
                        "🚨 **MT5 CONNECTION LOST!**\n\nThe bot can't reach the MT5 terminal. Signal generation is effectively paused.")