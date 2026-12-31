# bot/commands/market.py
"""Merged module: market, news, schedule."""

import asyncio
from datetime import datetime, timezone, timedelta, time as dtime
from telegram import Update
from telegram.ext import ContextTypes
from config import ALERT_STATE, TF_LABELS
from analysis import ALL
from bot.registry import command, callback
from bot.messaging import fit_lines, reply_md, md_safe, reply_photo_md, CAPTION_LIMIT
from core.db import get_recent_trades_for_chart, get_sl_cooldown_remaining_s
from core.mt5 import get_gold_symbol, get_broker_utc_offset_seconds
from core.evaluator import analyze_market
from charts import generate_chart_snapshot
from strategies import active_strategies, get_params, active_entries, STRATEGIES
from core.news_engine import fetch_economic_events, fetch_range, xauusd_tier
from charts.schedule import generate_schedule_chart
from core.guards import active_blocks
from utils.schedule import parse_schedule, next_change, idle_windows


# ==================== market ====================

# ---------------------------------------------------------------- market snapshots

@command("gold", "Real-Time Chart & Analysis", icon="📊", group="Market Analysis", order=1)
@callback("btn_gold")
async def gold_snapshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /gold command and menu button callbacks."""
    symbol = await asyncio.to_thread(get_gold_symbol) or "XAUUSD"

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="upload_photo")
    analysis = await asyncio.to_thread(analyze_market, symbol, ALL, False)

    if not analysis:
        await update.effective_message.reply_text("❌ Failed to fetch MT5 market data for Gold.")
        return

    close_p = analysis["close_price"]
    rsi_p = analysis["rsi_val"]
    atr_p = analysis["atr_val"]
    tf_lbl = analysis["tf_label"]
    struct = analysis["structure"]

    caption = (
        f"📊 **XAUUSD REAL-TIME MARKET SNAPSHOT**\n\n"
        f"• **Timeframe:** `{tf_lbl}` | **Price:** `${close_p:.2f}`\n"
        f"• **RSI (14):** `{rsi_p:.1f}` | **ATR (14):** `${atr_p:.2f}`\n"
        f"• **Structure:** `{struct}`\n"
        f"• **Trend:** EMA20 {'above' if analysis['entry_bullish'] else 'below'} EMA50\n"
        f"• **Macro Bias:** {'🟢 Bullish' if analysis['macro_bullish'] else '🔴 Bearish'}"
    )

    # Fetch recent trade history from database for chart overlay
    trades_db = await asyncio.to_thread(get_recent_trades_for_chart, 40, symbol)
    offset_s = await asyncio.to_thread(get_broker_utc_offset_seconds)

    entry_lbl = TF_LABELS.get(ALERT_STATE["entry_tf"], "")
    chart_buf = await asyncio.to_thread(
        generate_chart_snapshot,
        df=analysis["df_entry"],
        title=f"XAUUSD Real-Time Chart ({entry_lbl})",
        bars=100,
        near_zone=analysis.get("near_zone"),
        order_block=analysis.get("order_block"),
        macro_fvg=analysis.get("macro_fvg"),
        trades=trades_db,
        server_offset_s=offset_s,
    )

    if chart_buf:
        await update.effective_message.reply_photo(
            photo=chart_buf,
            caption=caption,
            parse_mode="Markdown"
        )
    else:
        await update.effective_message.reply_text(caption, parse_mode="Markdown")


@command("diagnose", "Live Signal Diagnostic Check", icon="🔍", group="Market Analysis", order=5, listed=False)
async def diagnose_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    symbol = await asyncio.to_thread(get_gold_symbol)
    analysis = await asyncio.to_thread(analyze_market, symbol, ALL) if symbol else None
    if not analysis:
        await update.message.reply_text("❌ Diagnostic failed: Unable to fetch MT5 market analysis.")
        return

    entry_lbl = TF_LABELS.get(ALERT_STATE["entry_tf"], "Entry")
    trend_lbl = TF_LABELS.get(ALERT_STATE["trend_tf"], "Trend")
    macro_lbl = TF_LABELS.get(ALERT_STATE["macro_tf"], "Macro")

    ob = analysis.get("order_block", {})
    ob_status = "None"
    if ob.get("bullish_ob"):
        ob_status = f"Bullish OB @ ${ob.get('ob_level')}"
    elif ob.get("bearish_ob"):
        ob_status = f"Bearish OB @ ${ob.get('ob_level')}"

    blocks = []
    for strat, window in active_entries():
        view = {**analysis, "ctx": analysis.get("ctxs", {}).get(strat.key), "window": window}
        blocks.append(strat.diagnose(view, get_params(strat.key)))
    strat_lines = "\n\n".join(b for b in blocks if b) or "🧩 *No strategy active right now*"

    msg = (
        "🔍 **LIVE TRIGGER DIAGNOSTIC**\n\n"
        f"📍 **Price:** `${analysis['close_price']}` | **14-ATR:** `${analysis['atr_val']}`\n"
        f"📈 **RSI:** `{analysis['rsi_val']}`\n\n"
        f"• **{entry_lbl} EMA:** {'🟢 Bull' if analysis['entry_bullish'] else '🔴 Bear'}\n"
        f"• **{trend_lbl} EMA:** {'🟢 Bull' if analysis['trend_bullish'] else '🔴 Bear'}\n"
        f"• **{macro_lbl} EMA:** {'🟢 Bull' if analysis['macro_bullish'] else '🔴 Bear'}\n\n"
        f"💧 **Liquidity Sweep:** Bullish={analysis['sweeps']['bullish_sweep']}, Bearish={analysis['sweeps']['bearish_sweep']}\n"
        f"⚡ **Fair Value Gap:** Bullish={analysis['fvg']['bullish_fvg']}, Bearish={analysis['fvg']['bearish_fvg']}\n"
        f"🧱 **Order Block:** {ob_status}\n"
        f"🎯 **Nearest S/R:** {analysis['near_zone']['type'].title() if analysis['near_zone'] else 'None'} @ ${analysis['near_zone']['price'] if analysis['near_zone'] else 'N/A'}"
    )
    if strat_lines:
        msg += f"\n\n{strat_lines}"
    await update.message.reply_text(msg, parse_mode="Markdown")


# ==================== news ====================

_IMPACTS = {"high": "🔴", "medium": "🟠", "low": "🟡", "holiday": "⚪", "all": ""}
_RELATIVE = {"yesterday": -1, "today": 0, "tomorrow": 1}
_WEEKDAYS = {name: i for i, names in enumerate((
    ("monday", "mon"), ("tuesday", "tue"), ("wednesday", "wed"), ("thursday", "thu"),
    ("friday", "fri"), ("saturday", "sat"), ("sunday", "sun"))) for name in names}
_USAGE = ("**Usage:** `/news [next] [day] [impact]`\n"
          "`/news` · `/news next` · `/news next friday` · `/news tomorrow` · `/news next all`")


@command("news", "XAUUSD Calendar (this + next week)", icon="🗓️", group="Market Analysis",
         usage="/news [next] [day] [impact]", order=3)
async def news_calendar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    today = datetime.now().astimezone().date()
    week_start = today - timedelta(days=(today.weekday() + 1) % 7)      # weeks run Sunday-Saturday

    nxt, day, impact = False, None, None
    for tok in (a.lower() for a in context.args or []):
        if tok in ("next", "nextweek"):
            nxt = True
        elif tok in ("week", "thisweek"):
            continue
        elif tok in _IMPACTS and impact is None:
            impact = tok
        elif (tok in _RELATIVE or tok in _WEEKDAYS) and day is None:
            day = tok
        else:
            await reply_md(msg, _USAGE)
            return
    if nxt and day in _RELATIVE:
        await reply_md(msg, _USAGE)
        return

    if day in _RELATIVE:
        first = last = today + timedelta(days=_RELATIVE[day])
    elif day:
        first = last = week_start + timedelta(days=(_WEEKDAYS[day] + 1) % 7 + 7 * nxt)
    else:
        first = week_start + timedelta(days=7 * nxt)
        last = first + timedelta(days=6)
    impact = impact or ("all" if day else "high")

    if week_start <= first and last <= week_start + timedelta(days=6):
        source = "ForexFactory"
        events = await fetch_economic_events(impact_level="all", currency="USD")
    else:
        source = "TradingView (impact ratings can differ)"
        events = await asyncio.to_thread(
            fetch_range,
            datetime.combine(first, dtime.min).astimezone(),
            datetime.combine(last, dtime.max).astimezone(),
        )
    if events is None:
        await reply_md(msg, "📡 Calendar unavailable. Try again in a few minutes.")
        return

    rows = []
    for ev in events:
        try:
            dt = datetime.fromisoformat(ev.get("date", "").replace("Z", "+00:00")).astimezone()
        except (ValueError, TypeError):
            continue
        level = str(ev.get("impact", "")).lower()
        if first <= dt.date() <= last and impact in ("all", level):
            rows.append((dt, level, ev))
    rows.sort(key=lambda r: r[0])

    span = f"{first:%a %d %b}" if first == last else f"{first:%d %b} – {last:%d %b}"
    lines = [f"🗓️ **XAUUSD CALENDAR — {span}**",
             f"{impact.upper()} impact · local time · {source}"]
    current = None
    for dt, level, ev in rows:
        if dt.date() != current:
            current = dt.date()
            lines.append(f"\n📅 **{dt:%A, %d %b}**")
        values = " | ".join(f"{label}: {md_safe(ev[key])}" for key, label in
                            (("actual", "Act"), ("forecast", "FC"), ("previous", "Prev")) if ev.get(key))
        star = " ★" if xauusd_tier(ev.get("title", "")) == 1 else ""
        lines.append(f"{_IMPACTS.get(level, '⚪')} `{dt:%H:%M}` {md_safe(ev.get('title'))}{star}"
                     + (f" ({values})" if values else ""))
    if not rows:
        lines.append("\nNo matching events.")

    chunk = ""
    for line in lines:                       # split long weeks instead of truncating
        if chunk and len(chunk) + len(line) > 3800:
            await reply_md(msg, chunk)
            chunk = ""
        chunk += line + "\n"
    await reply_md(msg, chunk)


# ==================== schedule ====================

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
