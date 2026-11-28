# bot/commands/market.py

import asyncio
from datetime import datetime, timezone, timedelta
from telegram import Update
from telegram.ext import ContextTypes

from config import ALERT_STATE, TF_LABELS
from analysis import ALL
from bot.registry import command, callback
from bot.messaging import fit_lines
from core.db import get_recent_trades_for_chart
from core.mt5 import get_gold_symbol, get_tick, get_broker_utc_offset_seconds
from core.news_engine import fetch_economic_events
from core.evaluator import analyze_market
from core.guards.spread import pips_of_spread
from charts import generate_chart_snapshot
from strategies import active_strategies, get_params, active_entries
from ._common import admin_only, md_safe


# ---------------------------------------------------------------- /news helpers

_NEWS_IMPACTS = ("high", "medium", "low", "holiday", "all")
_NEWS_RELATIVE_DAYS = {"yesterday": -1, "today": 0, "tomorrow": 1}
_NEWS_WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
_NEWS_IMPACT_EMOJI = {"high": "🔴", "medium": "🟠", "low": "🟡", "holiday": "⚪"}


def _news_resolve_day(token):
    today = datetime.now().astimezone().date()
    if token in _NEWS_RELATIVE_DAYS:
        return today + timedelta(days=_NEWS_RELATIVE_DAYS[token])
    if token in _NEWS_WEEKDAYS:
        monday = today - timedelta(days=today.weekday())
        return monday + timedelta(days=_NEWS_WEEKDAYS[token])
    return None


def _news_md_escape(text):
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def _news_usage_text():
    return (
        "⚠️ **Usage:** `/news [day] [impact]`\n\n"
        "**Day:** `today`, `yesterday`, `tomorrow`, or a weekday "
        "(`monday`…`sunday`, or `mon`…`sun`)\n"
        "**Impact:** `high`, `medium`, `low`, `holiday`, `all`\n\n"
        "**Examples:**\n"
        "• `/news` — whole week, HIGH impact\n"
        "• `/news today` — every impact level today\n"
        "• `/news tuesday` — every impact level on Tuesday\n"
        "• `/news friday high` — only HIGH impact on Friday\n"
        "• `/news medium` — whole week, MEDIUM impact"
    )


@command("news", "USD Calendar (day + impact)", icon="🗓️", group="Market Analysis", usage="/news [day] [impact]", order=3)
async def news_calendar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tokens = [a.strip().lower() for a in (context.args or []) if a.strip()]

    target_date = None
    day_token = None
    impact = None

    for tok in tokens:
        if tok in _NEWS_IMPACTS and impact is None:
            impact = tok
        elif target_date is None and _news_resolve_day(tok) is not None:
            target_date = _news_resolve_day(tok)
            day_token = tok
        else:
            await update.message.reply_text(_news_usage_text(), parse_mode="Markdown")
            return

    day_mode = target_date is not None
    if impact is None:
        impact = "all" if day_mode else "high"

    events = await fetch_economic_events(impact_level=impact, currency="USD")

    if events is None:
        await update.message.reply_text(
            "📡 **Network Error:** Unable to reach economic calendar server. Please try again in a few moments.",
            parse_mode="Markdown"
        )
        return

    parsed = []
    for ev in events:
        raw_date = ev.get("date", "")
        try:
            dt_utc = datetime.fromisoformat(raw_date.replace("Z", "+00:00")).astimezone(timezone.utc)
            parsed.append((dt_utc.astimezone(), ev))
        except (ValueError, TypeError):
            continue
    parsed.sort(key=lambda x: x[0])

    if day_mode:
        parsed = [(dt, ev) for dt, ev in parsed if dt.date() == target_date]

    tz_label = datetime.now().astimezone().strftime("%Z") or "LOCAL TIME"
    today_local = datetime.now().astimezone().date()

    if not parsed:
        if day_mode:
            pretty = target_date.strftime("%A, %b %d")
            note = ""
            if target_date < today_local - timedelta(days=0) and day_token != "today":
                note = "\n\n*The calendar feed only covers the current week.*"
            await update.message.reply_text(
                f"🟢 **No `{impact.upper()}` impact USD events on {pretty}.**{note}",
                parse_mode="Markdown"
            )
        else:
            await update.message.reply_text(
                f"🟢 **No `{impact.upper()}` impact USD events found for this week.**",
                parse_mode="Markdown"
            )
        return

    events_by_date = {}
    for dt_local, ev in parsed:
        events_by_date.setdefault(dt_local.date(), []).append((dt_local, ev))

    if day_mode:
        rel = {0: " (Today)", 1: " (Tomorrow)", -1: " (Yesterday)"}.get((target_date - today_local).days, "")
        header = (
            f"🗓️ **USD ECONOMIC CALENDAR — {target_date.strftime('%A, %b %d')}{rel}**\n"
            f"*{impact.upper()} impact | {tz_label} | {len(parsed)} event(s)*\n\n"
        )
    else:
        header = f"🗓️ **WEEKLY USD ECONOMIC CALENDAR ({impact.upper()} IMPACT | {tz_label})**\n\n"

    lines = [header]
    for date_key in sorted(events_by_date):
        if not day_mode:
            lines.append(f"📅 **{date_key.strftime('%A, %b %d')}**\n")
        for dt_local, ev in events_by_date[date_key]:
            title = _news_md_escape(ev.get("title", "N/A"))
            ev_imp = str(ev.get("impact", "")).strip().lower()
            badge = _NEWS_IMPACT_EMOJI.get(ev_imp, "⚪")
            forecast = _news_md_escape(str(ev.get("forecast", "") or "").strip())
            prev = _news_md_escape(str(ev.get("previous", "") or "").strip())
            actual = _news_md_escape(str(ev.get("actual", "") or "").strip())

            details = []
            if actual:
                details.append(f"Act: {actual}")
            if forecast:
                details.append(f"FC: {forecast}")
            if prev:
                details.append(f"Prev: {prev}")
            extra = f" ({' | '.join(details)})" if details else ""

            lines.append(f"  {badge} `{dt_local.strftime('%H:%M')}` — {title}{extra}\n")
        lines.append("\n")

    budget, out, used = 3900, [], 0
    for line in lines:
        if used + len(line) > budget:
            out.append("... *(truncated — narrow with a day or impact filter)*")
            break
        out.append(line)
        used += len(line)

    text = fit_lines(lines, note="... *(truncated — narrow with a day or impact filter)*", sep="")
    await update.message.reply_text(text, parse_mode="Markdown")


# ---------------------------------------------------------------- market snapshots

@command("spread", "Check Spread & Guard Status", icon="📏", group="Market Analysis", order=2)
@callback("btn_spread")
async def spread_check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    symbol = await asyncio.to_thread(get_gold_symbol)
    if not symbol:
        await update.effective_message.reply_text("❌ MT5 Gold symbol not found.")
        return
    tick = await asyncio.to_thread(get_tick, symbol)
    if not tick:
        await update.effective_message.reply_text("❌ Unable to fetch live tick data.")
        return

    bid, ask = round(tick.bid, 2), round(tick.ask, 2)
    spread_pips = pips_of_spread(tick)
    status_msg = "🟢 NORMAL" if spread_pips <= ALERT_STATE["max_allowed_spread_pips"] else "⚠️ HIGH (SCANNER PAUSED)"

    reply = (
        f"📊 **XAUUSD SPREAD CHECK**\n\n"
        f"• **Bid:** `${bid}` | **Ask:** `${ask}`\n"
        f"• **Spread:** `{spread_pips} pips` (Limit: `{ALERT_STATE['max_allowed_spread_pips']} pips`)\n"
        f"• **Status:** {status_msg}"
    )
    await update.effective_message.reply_text(reply, parse_mode="Markdown")


@command("gold", "Real-Time Chart & Analysis", icon="📊", group="Market Analysis", order=1)
@callback("btn_gold")
async def gold_snapshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /gold command and menu button callbacks."""
    symbol = await asyncio.to_thread(get_gold_symbol) or "XAUUSD"

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="upload_photo")
    analysis = await asyncio.to_thread(analyze_market, symbol, ALL)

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


@command("session", "Market Session Clock", icon="🕒", group="Market Analysis", order=4)
async def market_session(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now_utc = datetime.now(timezone.utc)
    ch = now_utc.hour
    now_local = now_utc.astimezone()

    sydney = (22 <= ch or ch < 7)
    tokyo = (0 <= ch < 9)
    london = (8 <= ch < 17)
    ny = (13 <= ch < 22)

    london_ny_overlap = london and ny
    asian_session = tokyo or sydney

    reply = (
        f"🕒 **GLOBAL MARKET SESSIONS** (UTC `{now_utc.strftime('%H:%M')}` · Local `{now_local.strftime('%H:%M %Z')}`)\n\n"
        f"🇦🇺 **Sydney:** {'OPEN 🟢' if sydney else 'CLOSED 🔴'}\n"
        f"🇯🇵 **Tokyo (Asian):** {'OPEN 🟢' if tokyo else 'CLOSED 🔴'}\n"
        f"🇬🇧 **London:** {'OPEN 🟢' if london else 'CLOSED 🔴'}\n"
        f"🇺🇸 **New York:** {'OPEN 🟢' if ny else 'CLOSED 🔴'}\n\n"
        f"{'⚡ **HIGH VOLATILITY OVERLAP! (London + NY)**' if london_ny_overlap else ''}"
        f"{'😴 **ASIAN CONSOLIDATION PHASE (Low Volatility for Gold)**' if asian_session and not (london or ny) else ''}"
    )
    await update.effective_message.reply_text(reply, parse_mode="Markdown")


@command("diagnose", "Live Signal Diagnostic Check", icon="🔍", group="Market Analysis", order=5)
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