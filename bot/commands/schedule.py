# bot/commands/schedule.py
import asyncio
from datetime import datetime, timezone, timedelta

from telegram import Update
from telegram.ext import ContextTypes

from config import ALERT_STATE
from bot.registry import command
from bot.messaging import reply_md, reply_photo_md, md_safe, CAPTION_LIMIT
from charts.schedule import generate_schedule_chart
from core.db import get_sl_cooldown_remaining_s
from core.guards import active_blocks
from strategies import STRATEGIES
from utils.schedule import parse_schedule, next_change, idle_windows


def _hhmm(h):
    m = round(h * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def _span(start, end):
    return f"{_hhmm(start)}–{_hhmm(end)}"


def _trading_mode():
    if not ALERT_STATE.get("auto_trade_enabled"):
        return "off"
    return "dry-run" if ALERT_STATE.get("trade_dry_run", True) else "LIVE"


def _strategy_lines(entries, now):
    """One line per strategy in priority order. Returns (lines, number open now)."""
    by_key = {}
    for key, start, end in entries:
        by_key.setdefault(key, []).append((start, end))

    hour = now.hour + now.minute / 60.0
    base = now.replace(second=0, microsecond=0)
    lines, open_n = [], 0
    for i, (key, windows) in enumerate(by_key.items(), 1):
        spans = ", ".join(_span(a, b) for a, b in windows)
        if key not in STRATEGIES:
            lines.append(f"⚠️ #{i} `{key}` {spans} · not installed")
            continue
        is_open, hours, _ = next_change(hour, windows)
        open_n += is_open
        if hours is None:
            when = "open all day"
        else:
            m = round(hours * 60)
            local = (base + timedelta(hours=hours)).astimezone()
            when = (f"{'closes' if is_open else 'opens'} in `{m // 60}h{m % 60:02d}m` "
                    f"({local:%H:%M} local)")
        lines.append(f"{'🟢' if is_open else '⚪'} #{i} `{key}` {spans} · {when}")
    return lines, open_n


@command("schedule", "Strategy Schedule vs Sessions (Chart)", icon="🗓️", group="Market Analysis", order=6)
async def schedule_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    try:
        entries = parse_schedule(ALERT_STATE.get("strategy_schedule", "off"))
    except ValueError as e:
        await msg.reply_text(f"❌ Invalid schedule: {e}")
        return

    scheduled = bool(entries)
    if not scheduled:                                # schedule off -> active_strategy runs 24h
        active = ALERT_STATE.get("active_strategy")
        if active in STRATEGIES:
            entries = [(active, 0.0, 24.0)]

    now = datetime.now(timezone.utc)
    scanner_on = ALERT_STATE.get("scanner_enabled")
    lines = [f"🗓️ **Schedule** (UTC) · now `{now:%H:%M}`",
             f"Scanner `{'on' if scanner_on else 'OFF'}` · Trading `{_trading_mode()}`"]
    if not scheduled:
        lines.append("Schedule is off; the active strategy runs 24h.")

    rows, open_n = _strategy_lines(entries, now)
    lines += [""] + (rows or ["No strategy is selected."])

    idle = idle_windows([(a, b) for k, a, b in entries if k in STRATEGIES])
    if idle and rows:
        lines.append(f"\n💤 No strategy: {', '.join(_span(a, b) for a, b in idle)}")
    max_open = ALERT_STATE.get("max_open_trades", 1)
    if open_n > max_open:
        lines.append(f"\n↕️ `{open_n}` open together, `{max_open}` trade slot(s): "
                     "on the same scan, the lower number goes first.")

    if scanner_on:
        blocks = active_blocks()
        blocks.pop("sl_cooldown", None)              # shown from the DB below, always current
        lines += [f"🔒 {md_safe(n)}: {md_safe(r)}" for n, r in blocks.items()]
    cooldown = await asyncio.to_thread(get_sl_cooldown_remaining_s)
    if cooldown > 0:
        lines.append(f"⏸️ SL cooldown: {cooldown / 60:.0f}m left")

    lines += ["", "Edit: `/set schedule key:start-end ...`"]
    text = "\n".join(lines)

    chart = await asyncio.to_thread(generate_schedule_chart, entries, now, set(STRATEGIES))
    if not chart:
        await reply_md(msg, text)
    elif len(text) <= CAPTION_LIMIT:
        await reply_photo_md(msg, chart, text)
    else:                                            # Telegram rejects long photo captions
        await msg.reply_photo(photo=chart)
        await reply_md(msg, text)